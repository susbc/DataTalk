"""标准血缘 JSON 导入模板（方案 §4.2 示例结构）。

作为「知识库构建」页的标准 JSON 导入起点：用户下载后在 tables /
column_lineage 等集合里补齐自己的元数据与血缘；顶层集合名与字段名
与 LineageDocument 一一对应，可直接通过 pydantic 校验。
"""
from __future__ import annotations

import json
from typing import Any, Dict

LINEAGE_TEMPLATE: Dict[str, Any] = {
    "metadata": {
        "schema_version": "1.0.0",
        "catalog": "hive",
        "environment": "prod",
        "collected_at": "2026-11-26T10:00:00+08:00",
        "parser": {"name": "datatalk-lineage", "version": "0.1.0"},
    },
    "layers": [
        {"id": "layer:ODS", "name": "ODS", "name_cn": "原始数据层", "level": 1},
        {"id": "layer:DWD", "name": "DWD", "name_cn": "明细数据层", "level": 2},
        {"id": "layer:DWS", "name": "DWS", "name_cn": "汇总数据层", "level": 3},
        {"id": "layer:ADS", "name": "ADS", "name_cn": "应用数据层", "level": 4},
    ],
    "domains": [
        {"id": "domain:order", "name": "order", "name_cn": "订单域"},
    ],
    "databases": [
        {"id": "database:hive:prod:ods", "catalog": "hive",
         "environment": "prod", "name": "ods"},
        {"id": "database:hive:prod:dwd", "catalog": "hive",
         "environment": "prod", "name": "dwd"},
    ],
    "tables": [
        {
            "id": "table:hive:prod:ods.ods_order_info",
            "qualified_name": "hive.prod.ods.ods_order_info",
            "catalog": "hive",
            "environment": "prod",
            "database": "ods",
            "name": "ods_order_info",
            "comment": "订单原始信息表",
            "layer_id": "layer:ODS",
            "domain_id": "domain:order",
            "table_type": "MANAGED_TABLE",
            "storage_format": "ORC",
            "data_grain": "一行代表一笔订单",
            "partition_keys": ["dt"],
            "columns": [
                {"id": "column:hive:prod:ods.ods_order_info.order_id",
                 "name": "order_id", "comment": "订单ID",
                 "data_type": "BIGINT", "ordinal_position": 1,
                 "is_primary_key": False, "is_partition_key": False,
                 "is_nullable": True, "semantic_type": "identifier"},
                {"id": "column:hive:prod:ods.ods_order_info.user_id",
                 "name": "user_id", "comment": "用户ID",
                 "data_type": "BIGINT", "ordinal_position": 2,
                 "semantic_type": "identifier"},
                {"id": "column:hive:prod:ods.ods_order_info.pay_amount",
                 "name": "pay_amount", "comment": "支付金额",
                 "data_type": "DECIMAL(18,2)", "ordinal_position": 3,
                 "semantic_type": "amount"},
                {"id": "column:hive:prod:ods.ods_order_info.dt",
                 "name": "dt", "comment": "业务日期分区",
                 "data_type": "STRING", "ordinal_position": 4,
                 "is_partition_key": True, "semantic_type": "date"},
            ],
        },
        {
            "id": "table:hive:prod:dwd.dwd_order_detail",
            "qualified_name": "hive.prod.dwd.dwd_order_detail",
            "catalog": "hive",
            "environment": "prod",
            "database": "dwd",
            "name": "dwd_order_detail",
            "comment": "订单明细事实表",
            "layer_id": "layer:DWD",
            "domain_id": "domain:order",
            "data_grain": "一行代表一笔订单",
            "partition_keys": ["dt"],
            "columns": [
                {"id": "column:hive:prod:dwd.dwd_order_detail.order_id",
                 "name": "order_id", "comment": "订单ID",
                 "data_type": "BIGINT", "ordinal_position": 1},
                {"id": "column:hive:prod:dwd.dwd_order_detail.pay_amount",
                 "name": "pay_amount", "comment": "订单支付金额",
                 "data_type": "DECIMAL(18,2)", "ordinal_position": 2},
                {"id": "column:hive:prod:dwd.dwd_order_detail.dt",
                 "name": "dt", "comment": "业务日期分区",
                 "data_type": "STRING", "ordinal_position": 3,
                 "is_partition_key": True, "semantic_type": "date"},
            ],
        },
    ],
    "processes": [
        {"id": "process:studio:890:54968467",
         "name": "dwd_order_detail_daily",
         "platform": "studio", "project_id": "890",
         "task_id": "54968467", "engine": "HIVE"},
    ],
    "sql_versions": [
        {"id": "sql:process:studio:890:54968467:sha256-example",
         "process_id": "process:studio:890:54968467",
         "sql_hash": "sha256-example",
         "sql_text": (
             "INSERT OVERWRITE TABLE dwd.dwd_order_detail PARTITION(dt) "
             "SELECT order_id, pay_amount, dt FROM ods.ods_order_info "
             "WHERE dt = '${BIZ_DATE_LINE}'"),
         "parser_version": "0.1.0", "parse_status": "SUCCESS"},
    ],
    "table_lineage": [
        {"id": "table-lineage:example-001",
         "source_table_id": "table:hive:prod:ods.ods_order_info",
         "target_table_id": "table:hive:prod:dwd.dwd_order_detail",
         "process_id": "process:studio:890:54968467",
         "sql_version_id": "sql:process:studio:890:54968467:sha256-example",
         "operation": "INSERT_OVERWRITE", "confidence": 1.0},
    ],
    "column_lineage": [
        {"id": "column-lineage:example-001", "lineage_group_id": "group-001",
         "source_column_ids": ["column:hive:prod:ods.ods_order_info.order_id"],
         "target_column_id": "column:hive:prod:dwd.dwd_order_detail.order_id",
         "relation_type": "DIRECT", "expression": "order_id",
         "process_id": "process:studio:890:54968467",
         "sql_version_id": "sql:process:studio:890:54968467:sha256-example",
         "confidence": 1.0, "verification_status": "PENDING"},
    ],
    "dependency_lineage": [
        {"id": "dependency:example-001",
         "source_column_id": "column:hive:prod:ods.ods_order_info.dt",
         "target_table_id": "table:hive:prod:dwd.dwd_order_detail",
         "dependency_type": "PARTITION_FILTER",
         "expression": "dt = '${BIZ_DATE_LINE}'",
         "process_id": "process:studio:890:54968467",
         "confidence": 1.0},
    ],
    "parse_issues": [],
}


def lineage_template_json() -> str:
    """模板序列化文本（下载用）。"""
    return json.dumps(LINEAGE_TEMPLATE, ensure_ascii=False, indent=2)
