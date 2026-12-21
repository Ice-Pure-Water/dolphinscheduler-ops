from app.schemas import ProjectOverview, RunSummary, TaskDefinition, TaskEdge, UnitData, UnitNode

PROJECT = ProjectOverview(
    id="jp-official-data",
    name="JP 官方数据",
    isDemo=True,
    taskCount=3,
    modules=["JP 文件处理", "Hive 连接器", "运行观测"],
    recentRuns=[
        RunSummary(
            id="demo-run-1",
            taskName="JP 官方周更处理",
            status="示例记录",
            summary="17 类文件 · 当前未接执行后端",
            happenedAt="演示数据",
        ),
        RunSummary(
            id="demo-run-2",
            taskName="JP ODS → DWS",
            status="未纳入",
            summary="后续阶段 SQL 资产",
            happenedAt="不代表实时",
        ),
    ],
)

_UNITS = [
    ("package", "包校验", "source.package.validate", "校验包清单与 MD5；通过后才解析。", ["source_packages[]"], ["validated_packages[]"], "平台控制单元"),
    ("parse", "TSV 解析", "jp.tsv.parse", "按锁定 header 流式解析 17 类 TSV。", ["validated_packages[]"], ["parsed_rows[]"], "DS 基础任务单元（未接入）"),
    ("schema", "结构校验", "data.schema.validate", "检查 header、列数、必要字段和 schema registry。", ["parsed_rows[]", "schema_registry"], ["valid_rows[]", "rejects[]"], "DS 基础任务单元（未接入）"),
    ("normalize", "规范化处理", "jp.tsv.normalize", "执行契约内清洗、行键生成、同包关联与跨周覆盖。", ["valid_rows[]", "batch_id"], ["raw_rows[]", "metrics"], "DS 基础任务单元（未接入）"),
    ("hive", "Hive raw 写入", "hive.raw.write", "写入 17 张 Hive raw 表；一行对应一行源记录。", ["raw_rows[]", "connection_ref"], ["write_receipt"], "DS 基础任务单元（未接入）"),
    ("reconcile", "质量对账", "data.reconcile", "比较源文件行数与 Hive 入库行数并输出质量摘要。", ["source_counts", "write_receipt"], ["reconciliation_result"], "DS 基础任务单元（未接入）"),
]

TASK = TaskDefinition(
    id="jp-weekly-ingestion",
    name="JP 官方周更处理",
    projectId=PROJECT.id,
    status="草稿示例",
    revision="v0.1-demo",
    isDemo=True,
    description="从 JPWAP / JPWRP / JPWAD / JPWRD 官方周包解析 17 类 TSV，并归档到 Hive raw。",
    nodes=[
        UnitNode(
            id=unit_id,
            type="unit",
            position={"x": 30.0 + index * 240, "y": 100.0},
            data=UnitData(
                label=label,
                unitId=contract,
                version="0.1-demo",
                detail=detail,
                inputs=inputs,
                outputs=outputs,
                executor=executor,
            ),
        )
        for index, (unit_id, label, contract, detail, inputs, outputs, executor) in enumerate(_UNITS)
    ],
    edges=[
        TaskEdge(id=f"e-{source}-{target}", source=source, target=target)
        for source, target in zip(
            ["package", "parse", "schema", "normalize", "hive"],
            ["parse", "schema", "normalize", "hive", "reconcile"],
            strict=True,
        )
    ],
)
