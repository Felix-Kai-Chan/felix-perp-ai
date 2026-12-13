# felix-perp-ai（LLM 交易助理旁路服务）

纯标准库（Python 3.9+），零第三方依赖，与 `felix-perp-engine/python/market_data` 保持一致的工程约定。

## 定位
- 旁路消费者：不侵入撮合/结算/合约核心。
- 唯一职责：把自然语言转成受控意图（JSON），配合"草稿 → 确认"闸门执行。
- AI 永不持有私钥；所有写动作必须用户确认。

## 批次进度
- 批次1（已完成）：服务骨架、工具/意图 JSON 契约、mock provider、`ai_sessions/ai_drafts/ai_audit` 建表、WS 回声、健康检查。
- 批次2（进行中）：只读工具（查价/查账户/查仓/查强平）、mock 意图解析、单测。

## 端点
- `GET /healthz` 健康检查
- `GET /api/ai/tools` 工具与意图契约（白名单）
- `GET /api/ai/intent?text=...` 调试：自然语言 → mock 意图
- `WS /ws/chat` 对话通道

## 运行
```bash
cd felix-perp-ai
AI_HOST=127.0.0.1 AI_PORT=8095 python3 -m felix_ai.server
```

### 建表（可选）
```bash
AI_PSQL_BIN=/Applications/Postgres.app/Contents/Versions/latest/bin/psql \
PG_DSN='postgres://postgres@localhost:5432/felix_perp_sepolia_test?sslmode=disable' \
python3 -c "from felix_ai import db,config; c=config.load(); db.ensure_schema(c.psql_bin,c.dsn); print('schema ok')"
```

## 配置（环境变量）
| 变量 | 缺省 | 说明 |
|------|------|------|
| `AI_HOST` | `127.0.0.1` | 监听地址 |
| `AI_PORT` | `8095` | 监听端口 |
| `AI_API_BASE` | `http://127.0.0.1:8081` | 现有 Go API 基址（只读工具数据源） |
| `AI_PSQL_BIN` | `psql` | psql 可执行文件路径 |
| `DATABASE_URL` / `PG_DSN` | 空 | 数据库连接串（建表用） |
| `AI_REQUIRE_DB` | `0` | 为 1 时启动强制要求数据库可用 |
| `AI_LLM_PROVIDER` | `mock` | 模型提供方（后续接 ollama/gemini/openrouter） |

## 测试
```bash
cd felix-perp-ai
python3 -m unittest discover -s tests -t . -v
```
