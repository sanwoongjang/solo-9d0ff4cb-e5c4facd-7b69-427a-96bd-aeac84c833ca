# 发布前双路径 GCC 核验服务

用 FastAPI 实现的发布前核验服务，含两块能力：

1. **双路径 GCC 核验**：按发布号接收**单文件 C 源码**，每次核验取同一份源码快照，
   在两个**干净目录**里各用 GCC 编译一次，且传给 GCC 的**源码绝对路径互不相同**；
   两个可执行文件**逐字节一致**才开放下载。编译失败会指明是哪一次出错，产物不同会报告首个差异位置。
2. **共享库依赖核对**（发布到旧机器前）：按发布号与预期 SHA256 选取当前通过核验的 ELF，
   用 `readelf` 读取 `DT_NEEDED` 与 GNU 版本需求，再按调用方提交的目标机库目录搜索顺序
   逐层核对依赖是否齐全，缺库/缺版本给出引用链与命中目录。

## 业务规则与实现对应

| 规则 | 实现 |
| --- | --- |
| 按发布号接收单文件 C 源码 | `POST /releases/{release_id}/source`（multipart 上传） |
| 同一份源码编译两次 | 上传时先落盘为不可变快照 `gen{N}/source.c`，两次编译都从该快照复制 |
| 两个干净目录、绝对路径不同 | 每次核验新建并清空 `gen{N}/build1`、`gen{N}/build2`，GCC 分别收到 `…/build1/source.c` 与 `…/build2/source.c` |
| 逐字节一致才开放下载 | 通过后才生成 `artifact-genN.bin`，`GET /releases/{id}/download` 仅在产物存在时返回 200，否则 409 |
| 编译失败指明哪次出错 | 结果中给出 `failed_attempt`（1 或 2）与该次 GCC 的 stderr；第一次失败时第二次跳过 |
| 产物不同报告首个差异位置 | 分块逐字节扫描，返回首个差异偏移（十进制/十六进制）、两侧字节值与上下文；长度不同也会报告 |
| 核验期间可替换同一发布号源码 | 每次上传 `generation + 1`，立即删除旧下载产物并发起新一代核验 |
| 换稿即关闭旧下载 | 上传处理在锁内先 `unlink` 旧产物、置空 `artifact_path`，随后才返回 |
| 旧核验晚结束不改写当前状态 | 后台任务结束时比对自己的代次与当前代次，过期则丢弃结果并清理自身快照，绝不回写状态/重开下载 |

并发模型：单 uvicorn worker + `asyncio` 锁保护全部状态；GCC/readelf 等阻塞操作通过
`asyncio.to_thread` 在线程池执行，不阻塞事件循环。状态保存在进程内存，文件落盘到 `/data`（Docker 命名卷）。

## 共享库依赖核对的业务规则与实现对应

| 规则 | 实现 |
| --- | --- |
| 按发布号 + 预期 SHA256 选取当前通过核验的 ELF | `POST /releases/{id}/dependency-check`；锁内确认产物可下载且重算摘要与 `expected_sha256` 完全一致才受理 |
| 找不到摘要匹配的当前可下载产物 -> 冲突 | 无产物/未通过/已换稿返回 409；摘要不一致返回 409 并回显当前产物真实 SHA256；未知发布号 404 |
| 用 readelf 读取 DT_NEEDED 与 GNU 版本需求 | `app/elfdeps.py` 调 `readelf -d`（NEEDED）与 `readelf -V`（仅解析 `.gnu.version_r`），按库归并版本标签 |
| 核对期间照常换稿，报告以受理时选中的文件为准 | 受理即在锁内把选中产物**复制为独立快照**（`/data/depchecks/<check_id>/artifact.elf`），随后的 readelf 与核对都在快照上进行；换稿删除原产物不影响在途核对，结束后清理快照 |
| 报告给出选中文件的 SHA256 | 响应固定包含 `selected_sha256`、`selected_generation`、`pinned_at_acceptance=true` |
| 调用方按目标机搜索顺序提交库目录清单 | 请求体 `library_dirs` 为有序数组；每个库列出 `file`、`provided_versions`（自身版本标签）与 `needs`（自身依赖的库及版本） |
| 逐层核对依赖 | BFS 从产物 DT_NEEDED 出发，沿每个命中库的 `needs` 逐层展开，全部边记录在 `edges_checked` |
| 同名库只取最先找到的文件 | 按目录顺序建“文件名 -> 首个命中”索引，目录内同名条目同样先到先得，后续条目被遮蔽 |
| 缺版本也不回退搜索 | 首个命中库缺版本时直接记缺项，不再查看后续目录的同名库 |
| 循环引用时每条引用的版本需求都要核对 | 每个库只展开一次（保证可终止），但**版本检查先于循环短路**：回边的版本需求照常逐条核对；环记录在 `cycles` |
| 报告依赖是否齐全，缺项给引用链 | `status=complete/incomplete`；`missing[].chain` 是从产物到缺项的完整节点链 |
| 缺版本标出实际命中的目录 | 缺版本项 `kind=missing_version` 带 `hit_dir`（旧库所在目录）与 `required_version`，方便查出旧库 |

> 说明：服务端不访问目标机文件系统。库目录清单是调用方对目标机现状的声明，
> 服务端只负责按声明做搜索顺序与版本核对；产物本身的依赖由容器内 `readelf` 实读。

### 核对报告字段

| 字段 | 含义 |
| --- | --- |
| `selected_sha256` / `selected_generation` | 受理时选中文件的 SHA256 与所属代次（报告始终以此文件为准） |
| `artifact_dt_needed` / `artifact_version_needs` | readelf 实读的产物直接依赖与版本需求 |
| `search_order` | 本次采用的目录搜索顺序 |
| `resolved_libraries` | 实际命中的库及其命中目录、提供的版本标签 |
| `edges_checked` | 逐条引用边：引用方、被依赖库、要求版本、是否命中、命中目录、该边上缺的版本 |
| `missing` | 缺项列表：`missing_library`（缺库）或 `missing_version`（缺版本，带 `hit_dir`），均含 `chain` 引用链 |
| `cycles` | 检测到的循环引用（环上文件与闭合引用链） |
| `summary` | 计数汇总（缺库数、缺版本数、环数等） |

## 目录结构

```
app/main.py            FastAPI 应用：双路径核验与依赖核对端点
app/elfdeps.py         readelf 解析（DT_NEEDED / GNU 版本需求）与逐层核对纯逻辑
Dockerfile             基于 gcc:14，内含 GCC + binutils(readelf) + Python + 依赖
docker-compose.yml     一键启动，命名卷持久化 /data
requirements.txt       Python 依赖（版本固定）
samples/
  hello_pass.c         样例 1：预期通过（产物逐字节一致）
  path_mismatch.c      样例 2：预期 mismatch（__FILE__ 嵌入不同绝对路径）
  compile_fail.c       样例 3：预期 failed（第 1 次编译即报错）
  dependency_check_example.json  依赖核对请求体样例（需替换 expected_sha256）
scripts/self_test.py          双路径核验端到端自测（49 项检查，纯标准库）
scripts/depcheck_self_test.py 依赖核对端到端自测（36 项检查，纯标准库）
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 服务监听 http://localhost:8000
```

镜像内已包含 GCC、binutils（提供 `readelf`）和全部 Python 依赖。
`docker-compose.yml` 里 `VERIFY_DELAY_SECONDS=2` 会让每次编译核验开始前固定等待 2 秒，
`DEPCHECK_DELAY_SECONDS=2` 会让每次依赖核对受理后固定等待 2 秒，方便在界面上演示
“核验期间换稿 / 核对期间换稿”；生产环境可设为 0。

## 在 /docs 演示

打开 <http://localhost:8000/docs>（Swagger UI），按下面顺序操作：

1. `POST /releases/{release_id}/source`：`release_id` 填例如 `demo`，
   `source` 选择 `samples/hello_pass.c`，Execute。响应中 `status=verifying`、`download_open=false`。
2. `GET /releases/{release_id}`：几秒后看到 `status=passed`，
   `latest_verification.attempts` 里两次编译的 `source_path` 分别位于 `build1`、`build2`，
   两个 SHA256 相同，`download_open=true`。
3. `GET /releases/{release_id}/download`：下载 ELF 可执行文件（响应头
   `Content-Disposition` 带代次文件名）。
4. 重新调用上传接口，`source` 改选 `samples/path_mismatch.c`：响应立刻显示
   `generation=2`、`download_open=false`（旧下载当场关闭）；核验结束后 `status=mismatch`，
   `first_difference` 给出首个差异字节偏移。
5. 再换成 `samples/compile_fail.c`：`status=failed`，`failed_attempt=1` 并附 GCC 诊断；
   此时下载接口返回 409。
6. 换稿交错演示：上传一个大源码后立刻再次上传新源码（compose 已配置 2 秒在途窗口），
   旧核验即使更晚结束，`GET /releases/{id}` 的代次、状态和下载都只反映最新一代。
7. 共享库依赖核对（先确保某发布号 `status=passed`）：
   - 先 `GET /releases/{id}/download` 下载产物并算出 SHA256（或先以空 `library_dirs`
     调用一次核对接口，从响应里读取产物真实的 `DT_NEEDED` 与版本需求）。
   - 在 `POST /releases/{id}/dependency-check` 的请求体里填入 `expected_sha256`
     与按目标机搜索顺序排列的 `library_dirs`（可参考
     `samples/dependency_check_example.json`）。
   - 同名库遮蔽：让第一个目录里的 `libc.so.6` 缺少产物要求的某个 `GLIBC_*` 版本，
     第二个目录放完整同名库——响应 `status=incomplete`，`missing[].hit_dir` 指向
     第一个（旧库）目录，证明未回退搜索。
   - 核对期间换稿：发起核对后在 2 秒窗口内重新上传源码（换稿会立即删除旧产物），
     核对仍返回 200，且 `selected_sha256` 是受理时旧文件的摘要；换稿后用旧摘要
     再次请求则得到 409。
   - 循环引用：在清单里构造 `libA -> libB -> libA`，响应 `cycles` 报告环，
     且回边上的版本需求同样出现在 `edges_checked` / `missing` 中。

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查，回显 GCC 与 readelf 路径 |
| GET | `/releases` | 列出全部发布号状态 |
| POST | `/releases/{release_id}/source` | 上传/替换源码并自动发起核验（201） |
| GET | `/releases/{release_id}` | 查询当前状态与最近一次核验详情 |
| GET | `/releases/{release_id}/download` | 下载通过核验的产物（未开放时 409） |
| POST | `/releases/{release_id}/dependency-check` | 按预期 SHA256 选取当前产物并逐层核对共享库依赖（冲突 409） |

`release_id` 限 1–64 位字母、数字、点、下划线、短横线；源码默认上限 1 MiB（`MAX_SOURCE_BYTES`）。
依赖核对请求体中 `expected_sha256` 为 64 位小写十六进制；库文件名不得含路径分隔符，
库目录数与单目录库数分别受 `MAX_LIB_DIRS`、`MAX_LIBS_PER_DIR` 限制。

## 本地自测

自测脚本自带服务启动逻辑，也可对已运行的服务执行：

```bash
# 方式一：脚本自行拉起临时服务（需要环境中已有 fastapi/uvicorn，可用 VERIFY_SELFTEST_PYLIBS 指依赖目录）
python3 -I scripts/self_test.py
python3 -I scripts/depcheck_self_test.py

# 方式二：对 compose 启动的服务执行
python3 -I scripts/self_test.py --base-url http://localhost:8000
python3 -I scripts/depcheck_self_test.py --base-url http://localhost:8000
```

`self_test.py` 覆盖：健康检查、路径差异（不同绝对路径且产物一致/不一致）、失败 attempt 定位、
首个差异偏移、换稿关闭下载、**重型核验在途换稿的交错场景（旧核验晚结束不改写状态）**、
失败后恢复、输入校验，共 49 项断言。

`depcheck_self_test.py` 覆盖：受理选择与 409/404 冲突、完整核对与 SHA256 回显、
**同名库遮蔽（缺版本不回退、标出命中目录）**、缺库多层引用链、
**循环引用（可终止、环检测、回边版本逐条核对）**、**核对期间换稿（报告以受理快照为准）**、
输入校验，共 36 项断言。

## 配置项（环境变量）

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `DATA_DIR` | `/data` | 快照、构建目录与产物的根目录 |
| `GCC_BIN` | `gcc` | GCC 可执行文件 |
| `READELF_BIN` | `readelf` | readelf 可执行文件（镜像由 binutils 提供） |
| `MAX_SOURCE_BYTES` | `1048576` | 单次上传源码大小上限 |
| `COMPILE_TIMEOUT` | `120` | 单次编译超时秒数 |
| `READELF_TIMEOUT` | `60` | 单次 readelf 调用超时秒数 |
| `VERIFY_DELAY_SECONDS` | `0`（compose 为 `2`） | 编译核验开始前固定等待，仅用于演示交错 |
| `DEPCHECK_DELAY_SECONDS` | `0`（compose 为 `2`） | 依赖核对受理后固定等待，仅用于演示“核对期间换稿” |
| `MAX_LIB_DIRS` | `64` | 单次核对允许的库目录数量上限 |
| `MAX_LIBS_PER_DIR` | `1024` | 单个库目录内允许的库数量上限 |

## 已知边界 / 余项

- 状态保存在进程内存，重启后需重新上传；文件在命名卷中保留但不会自动恢复内存状态。
- 单 uvicorn worker 设计；多 worker 水平扩展需要把状态与锁迁移到外部存储（如 Redis/数据库）。
- 未做身份认证与限流，默认假设部署在可信内网；对外暴露前需补认证、配额与上传审计。
- 逐字节可复现依赖工具链本身的可复现性；本服务固定编译参数（`-O2 -std=c11 -Wall`），
  不使用会注入路径的 `-g`。若源码主动嵌入路径（如 `__FILE__`、`__DATE__` 相关宏），
  两次产物会不同——这正是 `path_mismatch.c` 演示的预期行为。
- 依赖核对以调用方声明的库目录清单为准，服务端不登录目标机、不扫描真实文件系统；
  清单与目标机实际内容不一致时结论也会随之偏差。运行时动态加载（`dlopen`）的库、
  `LD_PRELOAD`、`RPATH/RUNPATH` 与加载器脚本规则不在本核对范围内。
- readelf 解析覆盖 ELF 动态段与 `.gnu.version_r` 的常见 GNU binutils 输出格式；
  非 ELF 产物（或 readelf 失败）返回 422 并附原因，不产生核对报告。
- 依赖核对为同步请求：受理后在同一 HTTP 请求内完成快照、readelf 与逐层核对；
  超大清单下的长耗时任务/异步报告化暂未实现（已有目录与库数量上限兜底）。
