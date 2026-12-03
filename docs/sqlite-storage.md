# SQLite 存储可靠性

AI Switch 的主配置和独立 KV 状态保存在 `~/.ai-switch/ai-switch.db` 的 `app_state` 表中。旧版 `data.json` 只在首次初始化时迁移，运行期间不再作为主数据源。

## 启动与并发

- SQLite 使用 WAL 和 `synchronous=FULL`。
- WAL 模式只在首次初始化连接上设置。每次请求创建的短连接不再重复执行 `PRAGMA journal_mode=WAL`，避免多个进程首次启动时争抢模式切换锁。
- 初始化把建表、首个 document 和 migration 记录放在一个 `BEGIN IMMEDIATE` 事务中。并发进程只能看到已完成的 store，或在有界时间内得到错误。
- 初始化锁等待默认上限为 1500ms，普通写入默认忙等待为 5000ms，可分别用 `AI_SWITCH_SQLITE_INIT_TIMEOUT_MS` 和 `AI_SWITCH_SQLITE_BUSY_TIMEOUT_MS` 调整；值会被限制在合理范围内。
- 文档写入与 KV 写入都经过进程内写锁和显式事务。跨进程竞争由 SQLite busy timeout 处理，失败会回滚并向调用方报告。

## 状态诊断

`get_storage_status()` 使用独立的短读探针，不触发初始化，也不解析完整 document。状态包含 `responsive`、`readable`、`probe_ms`、`document_bytes` 和错误原因。

`GET /api/health/monitor/status` 同时返回调度器 `thread_alive` 和 `storage`。当线程仍存活但 SQLite 不可读时，状态为 `storage_unavailable`，不会报告为正常 watching。`GET /api/diagnostics` 在数据库不可读时保留路径、文件和探针结果，跳过会再次等待 SQLite 的详细配置读取。

## 验证

隔离测试覆盖线程并发读写、外部事务持锁时的有界探针、6 个并发进程首次初始化，以及监控/诊断 API。重复压力验证执行 8 轮，每轮 8 个新进程，共 64 次初始化和 KV 写入，全部成功且探针可读；没有访问真实用户数据库或上游供应商。
