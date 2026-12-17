# 用 AI Agent 管理 SQL Server

首次接入时先核对当前服务器、数据库和登录身份，再授权写入。一个 MCP 进程会向连接它的客户端列出所有已配置的别名。

## 先接入一个库

1. 按 [README 的安装说明](README.md#1-install) 准备 Python 环境和 ODBC Driver 18。
2. 复制 [connections.example.json](connections.example.json) 为 `connections.json`。删除用不到的别名，修改服务器、端口、数据库名和身份。数据库名的大小写应与服务器返回值一致。只有 `aad-broker` 支持 `tenant_id`，其他登录方式设置该字段会在启动时被拒绝。
3. 使用 SQL 登录时，在环境变量中提供 `password_env` 指向的密码，或复制 [.env.example](.env.example) 为 `.env` 后填入。不要把密码写进聊天、客户端配置或连接清单。
4. 参照 [MCP 配置示例](examples/mcp.json)，将客户端的启动命令指向虚拟环境的 Python，参数指向 `server.py` 的绝对路径。修改配置后重启 MCP 进程。
5. 让 Agent 调用 `list_databases` 确认别名，再调用 `inspect_database`，指定 `report="health"`，核对实际连接。前者只读取配置，后者会连接 SQL Server。

## 根据授权方式选配置

| 需求 | 示例别名 | 设置 |
|---|---|---|
| 只查数据 | `prod` | `readonly: true`，沿用原有检查。数据库账号也应当只有所需查询权限 |
| 在开发库自由执行普通 SQL | `dev` | `readonly: false`，省略 `sql_mode` 时默认使用 `direct` |
| 每批 SQL 都要先看过再执行 | `review` | `readonly: false`，`sql_mode: "confirm"`，包括查询在内都要确认 |
| 只允许预先配置的更新和专用工具 | `actions` | `readonly: false`，`sql_mode: "tools_only"`，配置 `updates`，关闭通用 SQL 入口 |

如需严格限制操作范围，避免给同一 Agent 提供指向同一数据库的其他高权限连接。确认由 MCP 客户端处理。客户端须支持交互确认并将请求展示给操作者。不能完成确认时，服务不会执行需要确认的操作。

**需要审批时**，核对目标、操作内容及审批编号后，在客户端表单中勾选 `value` 并填写操作员标识 `approver`。标识可用 1 到 128 个字母、数字、下划线、点、加号、连字符、反斜杠或 @。只返回布尔值的旧客户端需要适配这个表单。此标识由客户端申报，服务无法独立验证本人身份。请使用能核实操作员身份并展示完整内容的客户端。不要在表单中填密码。

## 先预览，再更新

以示例中的 `order_status` 为例，先让 Agent 调用 `update_rows`。

```json
{
  "database": "actions",
  "action": "order_status",
  "keys": [1001, 1002],
  "values": { "Status": "Closed" }
}
```

第一次只返回当前值和拟修改的值。核对后，用相同参数并加上返回的 `preview_id` 再次调用。批准前无需保持数据库事务。批准后工具会在事务里锁定并核对记录、更新、核对影响行数并回读结果。预览中的字段发生变化时，需要重新预览。

- 每个动作配置一个整型或字符串唯一键、允许修改的字段，以及 1 到 100 之间的行数上限。建议使用有唯一索引的键。
- 使用可见的基础表，字段名要与实际大小写一致。预览和执行时都会检查表结构。启用 UPDATE 触发器或存在可能波及其他行的外键更新动作时会拒绝执行。修改唯一键涉及的字段或表上有计算列参与唯一键时，需要数据库级 `VIEW DEFINITION` 来核对外键。写入后还会比对实际更新的键和所有已配置字段。
- 金额可填 `12.34`。高精度值请用字符串，例如 `"12345678901234567890.12"`，避免客户端提前丢失精度。日期用 `"2026-12-18"`，时间和日期时间用不带时区的 ISO 格式。小数秒须符合列精度，最多保留六位。无法精确表示的金额和无效日期会被拒绝。
- 更新上限只适用于 `update_rows`。普通 `run_query` 的 1,000 行上限只限制返回的数据量。
- 每次调用使用独立连接。需一起提交的普通 SQL 放进同一次 `run_query`。不要跨调用使用临时表、切库或手动事务，也不要发送 `GO`。
- 程序会读取整批结果后再提交。发生错误时检查 MCP 的 `isError`。收到提交结果未知、回滚未确认、取消或通信超时提示后，先核对数据库再决定是否重试。存储过程内部自行提交及外部副作用不在普通事务保证范围内。

## 诊断与维护

| 想做的事 | 调用方式 |
|---|---|
| 查看索引使用情况或缺失索引建议 | `inspect_database` 的 `indexes` 或 `missing_indexes` |
| 查看阻塞、活动请求或缓存中累计 CPU 较高的查询 | `inspect_database` 的 `requests` 或 `expensive_queries` |
| 对比两个库可见的表和视图字段 | `compare_schema` 传入 `database` 和 `other`，可按 `schema` 缩小范围 |
| 新建空数据库 | 为可写别名单独启用 `create_database` 后，传入别名 `database` 和新库名 `name` |
| 创建备份、校验或恢复到新库 | `start_maintenance` 选择 `backup`、`verify` 或 `restore_copy`，随后用 `maintenance_status` 查询任务 |

**新建数据库** 默认关闭。在有建库权限的可写别名中加入 `"create_database": {}`，使用 SQL Server 默认目录。也可以配置 `"create_database": {"data_dir": "D:\\SQLData"}`，将数据和日志文件放在服务端已有的可写目录。重启后可调用 `create_database`，例如 `{"database":"admin","name":"Reporting_Stage"}`，把 `admin` 换成实际别名。库名以英文字母开头，仅含英文字母、数字和下划线，最多 64 个字符。

建库即使在 `direct` 模式下也要单独审批。工具使用独立的自动提交连接，拒绝重名，复查新库是否 `ONLINE`，不会自动重试。要让 Agent 连接新库，还需要为它配置别名并重启进程。

**备份和恢复** 默认关闭。需要时在可写别名中加入 [maintenance 配置](README.md#optional-sql-server-maintenance)。目录位于 SQL Server 所在机器，必须事先建立并限制访问。仅配置 `backup_dir` 时可以备份和校验，加入 `restore_dir` 后才能恢复副本。备份完成需检查状态为 `succeeded` 且 `verified` 为真。恢复要使用有效的 `backup_id` 和新的 `restore_as` 库名，不覆盖已有库。

每个进程同时运行最多两个维护任务，同一别名一次一个。任务状态保留在当前进程内。重启、超时或失败后先在服务器核实实际结果。备份文件和恢复副本需要按你的保留策略单独管理。

## 从审计记录核对结果

程序在 `local/sql-audit/` 按 UTC 日期生成 JSONL 文件。请确保服务可以写入，并设置访问权限和保留时间。记录包含参数摘要、数据库别名和执行状态，省略 SQL 原文、业务数据、结果行、备份编号、文件路径和新库名。

- 用 `approval_id` 关联审批和执行。客户端填写的 `approver` 与实际 SQL 登录名 `logins`、数据库用户 `principals` 分开记录。跨库对比按别名分别记录身份。维护任务可按 `job_id` 核对结果。
- 取消只说明客户端停止等待。请按同一 `id` 查看请求记录 `request` 和后台的 `transaction`、`autocommit` 或 `maintenance` 记录。即使请求显示 `cancelled`，事务仍可能已经提交。若后台结果为 `unknown` 或缺失，请先在 SQL Server 核查实际结果，避免重复执行。
