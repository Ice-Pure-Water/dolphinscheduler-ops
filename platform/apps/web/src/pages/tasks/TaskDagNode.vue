<script setup lang="ts">
import { computed } from 'vue'
import { Handle, Position, type Node, type NodeProps } from '@xyflow/vue'

interface NodeData extends Record<string, unknown> {
  label?: string
  unitId?: string
  version?: string
  sequence: number
  layout: 'horizontal' | 'vertical'
  onSelect: () => void
}

type UnitNode = Node<NodeData, 'unit'>
const props = defineProps<NodeProps<UnitNode>>()
const vertical = computed(() => props.data.layout === 'vertical')
const handleIn = computed(() => vertical.value ? Position.Top : Position.Left)
const handleOut = computed(() => vertical.value ? Position.Bottom : Position.Right)
</script>

<template>
  <div
    class="unit-node"
    :class="{ 'is-selected': selected, 'is-vertical': vertical }"
    role="button"
    tabindex="0"
    :aria-pressed="selected"
    :aria-label="`选择处理单元 ${data.label || id}`"
    @click="data.onSelect()"
    @keydown.enter.prevent="data.onSelect()"
    @keydown.space.prevent="data.onSelect()"
  >
    <Handle type="target" :position="handleIn" />
    <span class="unit-node__index">{{ String(data.sequence ?? 0).padStart(2, '0') }}</span>
    <strong>{{ data.label || id }}</strong>
    <small>{{ data.unitId || id }} <span aria-hidden="true">·</span> {{ data.version || '未指定版本' }}</small>
    <Handle type="source" :position="handleOut" />
  </div>
</template>

<style scoped>
.unit-node {
  position: relative;
  width: 180px;
  min-height: 74px;
  padding: 10px 12px 10px 15px;
  display: flex;
  flex-direction: column;
  justify-content: center;
  gap: 4px;
  border: 1px solid #dce7e0;
  border-left: 3px solid #167765;
  border-radius: 9px;
  background: #fff;
  color: #1b302d;
  box-shadow: 0 3px 10px rgb(25 55 43 / 7%);
}
.unit-node.is-selected { border-color: #75a997; border-left-color: #167765; box-shadow: 0 0 0 3px rgb(22 119 101 / 12%), 0 4px 12px rgb(25 55 43 / 9%); }
.unit-node:focus-visible { outline: 3px solid #31957f; outline-offset: 3px; }
.unit-node__index { color: #788681; font: 10px 'DM Mono', ui-monospace, monospace; letter-spacing: .04em; }
.unit-node strong { font: 650 14px/1.35 Manrope, 'Noto Sans SC', sans-serif; overflow-wrap: anywhere; }
.unit-node small { color: #788681; font: 10px/1.35 'DM Mono', 'Noto Sans SC', monospace; overflow-wrap: anywhere; }
.unit-node :deep(.vue-flow__handle) { width: 9px; height: 9px; border: 2px solid #fff; background: #78a394; }
.unit-node.is-vertical :deep(.vue-flow__handle) { left: 50%; }
</style>
