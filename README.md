# 部署日志双路分页器（log-pager）

值班员从**同一份**部署日志里查两类问题：

- **errors 路**：按级别（`level` 字段，默认 `ERROR`）查报错；
- **slow 路**：按毫秒耗时下限（`duration_ms` 字段，默认 `1000`）查慢请求。

源文件是 gzip 压缩的 JSONL，在 `/docs`（Swagger UI）上传。**整个会话只做一次顺序解压扫描**，两路各自按原行号顺序分页取结果；暂存区有字节上限，超了会暂停扫描，确认/取消释放空间后续扫。

## 启动

```bash
# Docker（推荐）
docker compose up --build
# → http://localhost:8000/docs

# 本地开发
pip install -r requirements-dev.txt
uvicorn app.main:app --reload

# 测试
python -m pytest tests/ -v
```

## 使用流程

1. `POST /sessions` — 上传 `*.jsonl.gz`，表单参数：
   `level`、`min_duration_ms`、`page_size`（每页行数上限）、`max_pending_bytes`（待确认日志的暂存字节上限）。
2. `POST /sessions/{sid}/streams/{errors|slow}/pages/next` — 取下一页（可选 `?limit=` 小于 page_size）。
3. `GET  /sessions/{sid}/streams/{stream}/pages/{page_no}` — **未确认**的页按原页号重取。
4. `POST /sessions/{sid}/streams/{stream}/pages/{page_no}/ack` — 确认一页，释放该页中无人再等的正文。
5. `POST /sessions/{sid}/streams/{stream}/cancel` — 停读一路，释放其全部暂存。
6. `GET  /sessions/{sid}` — 状态（暂存字节、暂停行号、预读行号、每路进度）。
7. `DELETE /sessions/{sid}` — 关闭会话、删除上传文件。

## 语义约定

- **字节计费**：按原始行字节数（不含换行符）计；两路命中同一行只暂存一份正文、只计一次；已发未确认的行仍计入暂存；预读的一行不计入。
- **暂停/续扫**：下一行（含预读行）放不下（`staged_bytes + 行字节 > max_pending_bytes`，等于上限可放）时暂停扫描，响应带 `paused=true`、`pause_line_no`、`staged_bytes`；任一路确认一页或取消后，释放无人再等的正文，下一次取页时空间够了就接着扫。
- **短页**：EOF、扫描暂停、或另一路停读时，有结果即交付不足 `page_size` 的短页（`short=true`）。
- **页序**：每路各自按原行号顺序出页，页号从 1 递增；已确认/已取消的页正文已释放，重取返回 409。
- **单次解压**：源文件在会话生命周期内只有一个顺序扫描句柄，取页/重取/确认/取消都不会重新解压（上传时另有 1 字节的 gzip 头校验）。
- **匹配规则**：`level` 字符串精确匹配（忽略大小写）；`duration_ms` 为数值且 `>= min_duration_ms`；坏 JSON 行、非对象行直接跳过且不计费。
- **数值保真**：日志行中的浮点词法以 `Decimal` 保留原始词法（解析不经过 float），高精度小数（如 38 位有效位）与超出 float 范围的合法 JSON 数值（如 `1e400`、`1e-400`）都按原值作为 JSON 数字返回；线上是严格 JSON，不会出现 `Infinity`/`NaN`。整数仍按 int 精确处理。重取页与首次交付的行号、数值完全一致。
- **原子交付**：取页先构造并渲染完整响应，**渲染成功后**才登记页号、推进 `delivered`；渲染失败（500）时已暂存的行原样保留、进度不动，客户端重试仍取同一批行、同一页号，不会跳行。未确认页始终可按原页号重取和确认；扫描沿原解压进度继续（仍只有一个顺序解压句柄）。

## 做成

- gzip JSONL 上传（/docs 可传），会话级配置四参数。
- 单次顺序解压扫描，双路（errors/slow）共享；两路命中同一行共用一份暂存正文（refs 计数）。
- 暂存字节上限背压：暂停时返回行号与暂存字节；预读一行不计费。
- 确认/取消释放无人再等的正文，空间够了续扫；一路停读后另一路可出短页。
- 每页行数上限（会话级 + 单页 limit）、未确认页按原页号重取、已发未确认行计入暂存。
- 数值保真编解码（`app/encoding.py`）：`parse_float=Decimal` 解析 + 递归序列化器，高精度小数与超 float 范围数值按原值输出为严格 JSON 数字。
- 取页/重取原子提交：响应渲染成功后才推进页号与交付进度，渲染失败可安全重试、不跳行。
- 状态查询、会话删除清理；Dockerfile + docker-compose.yml。

## 测过

- `tests/test_flow.py`（6 个用例）+ `tests/test_precision.py`（4 个用例）全过，Python 3.11 + FastAPI 0.165：
  - 两路命中同一行的样例：共享正文只计一次 → 暂停在行 4 → 确认续扫 → 再暂停在行 5 → slow 停读 → errors 出 EOF 短页；
  - 单次解压：monkeypatch 计数 `gzip.open`，取页/重取/确认/取消均不再打开源文件；
  - 每页行数上限与按序出页、单页 limit 截断；
  - 错误分支：重复确认/重取已确认页 409、未知页/流/会话 404、取消后取页 409、非 gzip 上传 400、坏行跳过；
  - 数值保真：`1e400`/`-1e400`/`1e-400`/38 位小数/38 位大整数，取页与重取的线上字节均为严格 JSON 且数值逐值保留（`1E+400` 等规范化指数词法，数值等于原词法）；`1e400` 与 `1.5e400` 正常命中 slow 路；
  - 原子重试：注入响应渲染失败后，取页返回 500 且 `delivered`/页号不推进；重试仍是同一页号、同一批行，未确认页可重取与确认，解压进度不回退。
  - `/docs` 与 OpenAPI 可用。
- 真机冒烟（uvicorn + curl）：上传 → 双路取页 → 严格 JSON 校验数值保真 → 重取 → 确认续扫 → 故障注入 500 → 重试不跳行 → 删除，全流程通过；两路共用正文的字节计费保持不变（行 1 两路命中只计一次）。
- docker-compose.yml 通过 YAML 解析校验；本机无 docker 守护进程，镜像构建未实际执行（Dockerfile 仅 `COPY app`，新增 `app/encoding.py` 已包含在构建上下文内，无需改配置）。

## 待补

- 会话与暂存全在内存，重启即失；无 TTL 过期清理（僵尸会话占内存）。
- 单进程模型；多 worker 需要外置共享状态（如 Redis）与文件锁。
- 无鉴权/多租户隔离；上传大小无限制、无限流。
- 匹配字段固定为 `level` / `duration_ms`；不支持多级别、正则、时间窗过滤。
- 续扫是惰性的（下次取页时触发）；没有后台主动推进或 WebSocket/Webhook 通知。
- 坏行只跳过，没有死信队列/统计指标（如 Prometheus）。
- 数值在服务端与线上字节均保真，但消费端若用默认 float 解析（如 `json.tool`、JavaScript `JSON.parse`）仍会按 IEEE-754 舍入/钳制；需要保真的客户端应使用 decimal/大整数解析器。
- 输出采用 Decimal 的规范化词法（如 `1e400` → `1E+400`、`-0.00..1` → 指数形式），数值与原词法相等但不保证字符逐字相同。
