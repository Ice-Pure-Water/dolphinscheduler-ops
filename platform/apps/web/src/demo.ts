import type { ProjectOverview, TaskDefinition } from './types'

export const demoProject: ProjectOverview = {
  id: 'jp-official-data',
  name: 'JP 官方数据',
  isDemo: true,
  taskCount: 3,
  modules: ['JP 文件处理', 'Hive 连接器', '运行观测'],
  recentRuns: [
    { id: 'demo-run-1', taskName: 'JP 官方周更处理', status: '示例记录', summary: '17 类文件 · 当前未接执行后端', happenedAt: '演示数据' },
    { id: 'demo-run-2', taskName: 'JP ODS → DWS', status: '未纳入', summary: '后续阶段 SQL 资产', happenedAt: '不代表实时' },
  ],
}

export const demoTask: TaskDefinition = {
  id: 'jp-weekly-ingestion',
  name: 'JP 官方周更处理',
  projectId: demoProject.id,
  status: '草稿示例',
  revision: 'v0.1-demo',
  isDemo: true,
  description: '从 JPWAP / JPWRP / JPWAD / JPWRD 官方周包解析 17 类 TSV，并归档到 Hive raw。',
  nodes: [
    { id: 'package', type: 'unit', position: { x: 30, y: 100 }, data: { label: '包校验', unitId: 'source.package.validate', version: '1.0', detail: '校验包清单与 MD5；校验通过后才允许解析。', inputs: ['source_packages[]'], outputs: ['validated_packages[]'], executor: '平台控制单元' } },
    { id: 'parse', type: 'unit', position: { x: 270, y: 100 }, data: { label: 'TSV 解析', unitId: 'jp.tsv.parse', version: '0.4', detail: '按已锁定 header 流式解析 17 类 TSV。', inputs: ['validated_packages[]'], outputs: ['parsed_rows[]'], executor: 'DS 基础任务单元（未接入）' } },
    { id: 'schema', type: 'unit', position: { x: 510, y: 100 }, data: { label: '结构校验', unitId: 'data.schema.validate', version: '1.0', detail: '检查 header、列数、必要字段与 schema registry。', inputs: ['parsed_rows[]', 'schema_registry'], outputs: ['valid_rows[]', 'rejects[]'], executor: 'DS 基础任务单元（未接入）' } },
    { id: 'normalize', type: 'unit', position: { x: 750, y: 100 }, data: { label: '规范化处理', unitId: 'jp.tsv.normalize', version: '0.4', detail: '执行契约内清洗、行键生成、同包关联与跨周覆盖。', inputs: ['valid_rows[]', 'batch_id'], outputs: ['raw_rows[]', 'metrics'], executor: 'DS 基础任务单元（未接入）' } },
    { id: 'hive', type: 'unit', position: { x: 990, y: 100 }, data: { label: 'Hive raw 写入', unitId: 'hive.raw.write', version: '0.2', detail: '写入 17 张 Hive raw 表；一行对应一行源 TSV 记录。', inputs: ['raw_rows[]', 'connection_ref'], outputs: ['write_receipt'], executor: 'DS 基础任务单元（未接入）' } },
    { id: 'reconcile', type: 'unit', position: { x: 1230, y: 100 }, data: { label: '质量对账', unitId: 'data.reconcile', version: '1.0', detail: '比较源文件行数与 Hive 入库行数，输出质量摘要。', inputs: ['source_counts', 'write_receipt'], outputs: ['reconciliation_result'], executor: 'DS 基础任务单元（未接入）' } },
  ],
  edges: [
    { id: 'e1', source: 'package', target: 'parse' },
    { id: 'e2', source: 'parse', target: 'schema' },
    { id: 'e3', source: 'schema', target: 'normalize' },
    { id: 'e4', source: 'normalize', target: 'hive' },
    { id: 'e5', source: 'hive', target: 'reconcile' },
  ],
}
