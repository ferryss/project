# ECP 采购公告监控系统

自动抓取国家电网 ECP 平台采购公告，下载公告文件并提取正文，调用大模型判断是否符合玄华智能业务，将匹配项目通过飞书机器人推送通知。

---

## 目录结构

```
project/
├── ecp_monitor.py          # 主脚本
├── spec.md                 # 玄华智能业务匹配规则
├── .env                    # 配置文件（API Key、Webhook 等）
├── requirements.txt        # 依赖清单
├── data/
│   └── processed_projects.json   # 已处理项目记录（增量去重）
├── reports/                # 每个项目的 Markdown 分析报告
└── downloads/              # 公告文件临时目录（每轮处理后自动清空）
```

---

## 安装

```bash
pip install -r requirements.txt
playwright install chromium
```


---

## 运行

```bash
# 单次运行（测试用）
python ecp_monitor.py --once

# 持续轮询（每 30 分钟，默认）
python ecp_monitor.py

# 自定义间隔（如 10 分钟）
python ecp_monitor.py --interval 600

# 指定日期补跑历史
python ecp_monitor.py --once --date 2026-06-11
```

---

## 工作流程

```
每 30 分钟
  │
  ├─ 1. 抓取列表页 → 筛选当天项目
  ├─ 2. 对比 processed_projects.json → 过滤已处理
  ├─ 3. 逐项抓取详情页（采购人、截止时间、开标地点等）
  ├─ 4. 下载公告文件（变更公告页同时下载原公告 + 变更公告）
  ├─ 5. 提取正文（zip/docx/pdf/txt，兼容 GBK/UTF-8 中文文件名）
  ├─ 6. 调用大模型，以 spec.md 为准则判断是否匹配
  ├─ 7. 写入 JSON 记录 + 生成 Markdown 报告
  ├─ 8. 匹配项目 → 发送飞书通知
  └─ 9. 清空 downloads 目录
```

---

## 飞书通知

只有 `is_match=True` 的项目才会推送。

**发送请求体**（POST JSON）：

```json
{
  "msg_type": "text",
  "content": {
    "name": "项目名称",
    "status": "采购项目状态",
    "code": "采购项目编号",
    "project_type": "采购类型",
    "deadline": "采购文件获取截止时间",
    "open_time": "开启应答文件时间",
    "announcement_download_url": "公告文件下载地址",
    "detail_url": "详情页 URL",
    "match_level": "高度匹配 / 边缘匹配",
    "match_icon": "✅ / ⚠️",
    "match_reason": "判定理由"
  }
}
```

在飞书流程触发器中按上述字段名配置参数，后续节点通过 `content.name`、`content.code` 等变量引用。

---

## 数据记录字段说明

`data/processed_projects.json` 中每条记录的字段：

| 字段 | 说明 |
|------|------|
| `code` | 采购项目编号 |
| `name` | 项目名称 |
| `status` | 项目状态 |
| `create_date` | 创建日期 |
| `detail_url` | 详情页 URL |
| `purchaser` | 采购人 |
| `project_type` | 采购类型 |
| `deadline` | 采购文件获取截止时间 |
| `open_time` | 开启应答文件时间 |
| `open_location` | 开启应答文件地点 |
| `announcement_download_url` | 公告文件下载地址 |
| `announcement_file` | 本地文件路径（临时） |
| `is_match` | 是否匹配（true/false） |
| `match_level` | 高度匹配 / 边缘匹配 / 不匹配 |
| `match_reason` | 判定理由 |
| `recommendation` | 建议行动 |
| `report_file` | Markdown 报告路径 |
| `processed_at` | 处理时间 |
| `send_status` | 飞书发送状态（0=未发送，1=已发送） |
