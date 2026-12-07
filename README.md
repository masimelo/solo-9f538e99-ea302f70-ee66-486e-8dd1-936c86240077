# CI 合并基点改动文件查询服务

CI 想按“本次改动了哪些文件”选跑测试，但 CI 里的仓库通常是**深度 1 浅克隆**：
真正的合并基点（merge base）可能在截断线之外，`git merge-base` 会**漏报**或给出
截断边界上的候选，进而算出错误的改动文件集合，导致该跑的测试没跑。

本项目用 **FastAPI** 提供一个查询服务，并随 **Docker Compose** 启动；仓库内置一个
**含两个合并提交**的本地 Git 样例 `sample-repo`。在 `/docs` 选择目标分支与提交分支、
填写“两端合计可加深的层数”后，服务会：

1. **受理时固定两端提交**（在完整样例仓库中把分支名解析为不可变的完整 SHA）；
2. 为每次请求创建一个**真实的 `--depth=1` 浅克隆**（经 `file://` 传输，确保 shallow 语义生效）；
3. 按额度在两端之间**轮询、逐层补取历史**（每层一次真实 `git fetch`，按父提交代拉取）；
4. 每补一层就重新核验：`git merge-base --all` 唯一候选 **且** 候选不在 `.git/shallow`
   截断边界上 **且** 内置 DAG 复核与 git 一致；
5. 一旦查实**唯一合并基点**，即使更老的历史仍未取，也返回基点以及
   `git diff --name-status <base> <source>` 的改动文件；
6. 额度用尽仍不能查实时，返回原因并明确建议**跑全量测试**；
7. 响应中列出**两端各加深了几层、实际补取（fetch）次数**和逐条补取账目。

---

## 快速开始

### 方式一：Docker Compose（任务约定的启动方式）

```bash
docker compose up --build
```

启动后：

- 交互式文档（选分支、填层数）：<http://localhost:8000/docs>
- 简易查询页：<http://localhost:8000/>
- 健康检查：<http://localhost:8000/healthz>

镜像构建时会执行 `scripts/build_sample_repo.py --target /data/sample-repo`，
把含合并提交的样例直接烤进镜像，无需额外准备仓库。

> 本交付环境的沙箱内没有 `docker`/`podman` 二进制、也没有 Docker daemon，
> 因此 Compose 未能在该沙箱内实际 `up`；Compose YAML 已通过解析校验，
> 同一套应用代码已用本机 Python + uvicorn + pytest 完成真实验证（见下文“验证记录”）。
> 在有 Docker 的机器上 `docker compose up --build` 即可。

### 方式二：本地直接运行（已在本环境验证）

```bash
python3 -m pip install --user -r requirements.txt   # 或使用 venv
python3 scripts/build_sample_repo.py                  # 生成 data/sample-repo
python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

然后打开 <http://127.0.0.1:8000/docs>。

### 跑测试与冒烟

```bash
python3 -m pip install --user -r requirements-dev.txt
python3 -m pytest tests/ -q                 # 33 passed
python3 scripts/smoke_check.py              # 对正在运行的服务做 25 项端到端断言
```

---

## 在 /docs 里怎么用

打开 `/docs` → 找到 `GET /api/v1/resolve` → **Try it out**：

| 参数 | 说明 | 默认 |
| --- | --- | --- |
| `target_branch` | 目标（基准）分支，下拉枚举自样例仓库 | `main` |
| `source_branch` | 提交（被评估改动）分支，下拉枚举自样例仓库 | `feature/login` |
| `budget` | 两端**合计**可加深的层数，`0–100`；轮询分配（目标端先开始） | `8` |

对内置样例，关键阈值是 **`budget=6`**：

- `budget=0…5` → `status="unverified"`，建议全量测试；
- `budget≥6` → 第 6 次补取后查实唯一基点 `M6`（两端各加深 3 层、共 6 次 fetch）。

也可以用 POST（便于 CI 集成）：

```bash
curl -sS -X POST http://localhost:8000/api/v1/resolve \
  -H 'Content-Type: application/json' \
  -d '{"target_branch":"main","source_branch":"feature/login","budget":6}'
```

真实响应样例见 [`examples/response-verified.json`](examples/response-verified.json)
与 [`examples/response-unverified.json`](examples/response-unverified.json)。

---

## 内置样例拓扑（含合并提交）

样例由 [`app/fixture.py`](app/fixture.py) 确定性生成（固定作者/提交日期，SHA 可复现）：

```text
main (target A = T = 3edbb04a)
  R init ─ A1 settings ─ A2 db ─ A3 models ─ A4 auth_core
                                                     │
  feature/payments 从 A2 分出：                       │
      A2 ─ P1 billing ─ P2 invoice                  │
           └──────── MP  Merge 'feature/payments' into main (合并提交 #1, 父母 A4,P2)
                      └ M5 wire payments ─ M6 tracing middleware  ← 真正的唯一合并基点
                                                                │
  feature/login 从 A4 分出：                                     │
      A4 ─ L1 login endpoint ─ L2 security                      │
           └──────── ML  Merge 'main' into feature/login (合并提交 #2, 父母 L2, M6)
                      └ L3 加固+settings.ttl ─ L4 login tests (source B = F = 0dea05d7)
  main 在 login 合并之后继续：
      M6 ─ T tune settings (timeout 60)   ← 目标端尖
```

- 完整仓库里 `git merge-base main feature/login` = **M6 `e2393ff9`**
  （`main: add tracing middleware`），唯一。
- 原因：login 分支通过合并提交 `ML` 合入的是 **M6**；而目标尖 `T` 是那次合并之后才提交的。
- 深度 1 克隆只有 `T`、`F` 和 `feature/payments` 尖 `P2` 三个边界，
  直接 `git merge-base --all T F` 返回空（**漏报**）。
- 从 M6 到提交侧 F 的改动恰好是 login 特性的 5 个文件：
  `app/routers/__init__.py`(A)、`app/routers/login.py`(A)、`app/security.py`(A)、
  `app/settings.py`(M)、`tests/test_login.py`(A)，统计 `+20/-1`。
  若错误地用更早的分叉点 A4 当基点，就会把 payments/middleware 等主支改动也算进来，
  造成测试过量选择——这正是本服务要避免的浅历史误判。

---

## 算法与关键工程决策

实现集中在 [`app/gitops.py`](app/gitops.py)。

### 每请求流程

1. **受理固定**：在完整 origin 样例仓库执行 `git rev-parse --verify refs/heads/<branch>`，
   得到两端不可变 SHA 与主题；分支不存在返回 404。
2. **真实浅克隆**：`git clone --depth=1 --no-single-branch --no-tags file://<sample> <tmp>`。
   启动后校验 `.git/shallow` 存在且包含两端尖 SHA，否则直接报错
   （防止深度被静默忽略的“假浅克隆”）。
3. **按端按层补取**：每端维护自己的前沿（初始为端点 SHA）。一层 = 把前沿每个提交的
   **原始父提交**（直接读 commit 对象的 `parent` 行，不受 shallow graft 影响）展开为下一代；
   对其中对象尚不存在的父提交，执行**一次**
   `git fetch --no-tags --depth=1 file://<sample> [<sha> ...]`
   （一个合并的两个父可在同一次 fetch 中拉取）。轮询顺序 target → source → target → …，
   到达根的一端自动跳过、额度让给另一端。
4. **shallow 边界对账**：定向 `--depth=1 <sha>` 不会清理旧的 shallow 标记，
   服务在每层后重写 `.git/shallow`：剔除“所有父对象均已存在”的陈旧边界，
   保留“至少一个父对象缺失”的真实截断点。
5. **唯一性核验**：
   - `git merge-base --all A B` 恰好返回 1 个候选 M；
   - M 不在对账后的 `.git/shallow` 中（即 M 不是截断边界，父边已在库）；
   - 内置 Python DAG 按相同 graft 语义独立计算全部极大公共祖先，与 git 结果一致；
   - `git merge-base --is-ancestor` 双向复核。
   任一不满足即 `unverified` 并给出具体阻断原因。
6. **改动文件**：核验通过后在同一克隆执行
   `git diff --name-status --find-renames=40% M B` 与 `--numstat`，
   返回路径、状态（A/M/D/R…）与增删行统计。M 的树在按层 fetch 时已随提交入库。
7. **清理**：请求结束删除私有临时克隆（调试可 `keep_workdir`）。

### 两个实测得到的坑（已在代码中处理）

- **本地路径克隆会“假浅”**：`git clone --depth=1 /path/to/repo` 走 local 传输，
  硬链接/直接复用整个对象库且不写 `.git/shallow`，深度限制被静默忽略。
  改用 `file://` URL 强制走 `git-upload-pack`，才是题目要求的“真实深度 1 浅克隆”。
- **`git fetch --deepen=1 <branch>` 不按端隔离**：实测它会把整个浅克隆的所有分支边界
  同时向前推进一代（无论命令里点名哪个分支）。若用它做两端额度记账，
  “两端各加深几层”会变成账面虚构。因此本服务改用**按父提交代的 SHA 分层 fetch**，
  每次 fetch 都明确归属某一端、某一层，`fetch_count` 即真实 fetch 调用数。

### 响应中的账目

`deepening` 字段：

- `budget`：受理额度；`total_layers / target_layers / source_layers`：实际加深层数；
- `budget_remaining`：剩余额度；
- `supplemental_fetch_count`：初始克隆之外的真实补取次数；
- `fetch_log[]`：每次补取的序号、端、该端层号、本代提交 SHA、实际缺失 SHA、
  是否发起 fetch、新增 commit 对象数、是否成功；
- `initial_clone`：初始浅克隆命令形态、传输方式与初始边界数。

---

## API 一览

| 方法与路径 | 作用 |
| --- | --- |
| `GET /healthz` | 健康检查 + 样例仓库是否就绪 + 分支列表 |
| `GET /api/v1/branches` | 样例分支（name/sha/subject） |
| `GET /api/v1/resolve?target_branch=&source_branch=&budget=` | 查询（/docs 表单使用） |
| `POST /api/v1/resolve` | 同功能 JSON 受理 |
| `GET /` | 零依赖中文查询页（原生 JS） |

业务结果即使“查不实”也返回 **HTTP 200**，用 `status` 区分
`verified` / `unverified`；分支不存在为 404，额度越界/类型错误为 422，git 故障为 502。

`unverified` 响应会携带 `reason`（含两端层数、fetch 次数与具体阻断点）、
`verification.blockers` 和 `recommendation="run_full_test_suite"`。

---

## 验证记录（收尾核对）

### 自动化测试：`python3 -m pytest tests/ -q` → **33 passed**

- `tests/test_fixture_topology.py`（4）：样例恰有 2 个合并提交且主题正确；
  完整仓库唯一基点 = M6；M6→F 改动文件集合与状态精确符合预期；三个分支齐全。
- `tests/test_gitops.py`（17）：
  - 新建克隆确为真实 depth-1（`.git/shallow` 含两端尖、M6 对象不存在）；
  - **浅历史误判自测**：裸 depth-1 的 `git merge-base --all` 返回空/非真基；
    白盒把候选 M 伪造成 shallow 边界时，核验器拒绝采信；
  - `budget=0` 零 fetch 且建议全量；`budget=5` 用尽额度（3/2 层、5 次 fetch）仍不可查实；
  - `budget=6` 查实 M6，账目 3/3 层、6 次 fetch，末层合并父代
    `[L2, M6]` 中仅 L2 需补取（M6 已由目标端取到），改动文件 5 个且状态正确；
  - `budget=20` 到点即停（仍只花 6 层）；
  - **预算扫描性质测试 `budget=0..9`**：低于 6 一律 `unverified` 且不返回任何基点，
    达到 6 一律返回与完整仓库一致的真基点——保证服务永远不会把浅历史误判结果当答案；
  - 未知分支抛 `UnknownBranchError`；两端相同返回平凡已验证。
- `tests/test_api.py`（12）：healthz、分支、GET/POST、budget=0/6、404、422、
  `/docs` 与 `/openapi.json` 中分支枚举下拉和默认值、首页、JSON 可序列化。

### 真机 HTTP 冒烟：`python3 scripts/smoke_check.py` → **25/25 PASS**

对本机 `uvicorn app.main:app`（默认指向 `/workspace/data/sample-repo`）实测：
`/docs` 与 OpenAPI 枚举、budget=0/5/6 三种结局、账目数字、改动清单、POST 对等、
404/422 全部符合预期。两份真实响应保存在 [`examples/`](examples/)。

### 预算—结局对照表（内置样例，轮询 target 先）

| budget | 目标层 | 提交层 | 补取次数 | 结果 |
| --- | --- | --- | --- | --- |
| 0 | 0 | 0 | 0 | unverified：深度 1 无共同祖先，建议全量 |
| 1 | 1 | 0 | 1 | unverified |
| 2 | 1 | 1 | 2 | unverified |
| 3 | 2 | 1 | 3 | unverified |
| 4 | 2 | 2 | 4 | unverified（ML 仍为截断 graft） |
| 5 | 3 | 2 | 5 | unverified（额度用尽，阻断原因入响应） |
| **6** | **3** | **3** | **6** | **verified：唯一基点 M6，返回 5 个改动文件** |
| 7–100 | 3 | 3 | 6 | verified（到点即停，预算为上限） |

---

## 已实现 / 已验证 / 待完成

### ✅ 已实现

- FastAPI 查询服务：`GET /api/v1/resolve`（query，/docs 表单）、`POST /api/v1/resolve`（JSON）、
  `GET /api/v1/branches`、`GET /healthz`、`GET /` 中文查询页；
- `/docs` 参数按样例真实分支名注入 `enum` 下拉与默认值（`main` / `feature/login` / `budget=8`）；
- 每次请求固定两端完整 SHA；私有临时目录中的**真实 depth-1 `file://` 浅克隆**（含 shallow 校验）；
- 两端合计层数额度 + 轮询逐层补取，按父提交代 SHA `fetch --depth=1`，
  逐端逐次记录层数与真实 fetch 次数；
- `.git/shallow` 边界对账；git + 内置 DAG 双重唯一基点核验；
  不满足时返回中文原因、阻断项与“跑全量测试”建议；
- 核验通过后返回基点信息、`name-status` 改动文件（含重命名识别）与增删统计；
- 确定性、含两个合并提交的本地 Git 样例构建器（`app/fixture.py` +
  `scripts/build_sample_repo.py`，构建镜像时执行，也可本地生成 `data/sample-repo`）；
- Dockerfile（`python:3.11-slim` + git + 烤入样例 + healthcheck）与 `docker-compose.yml`；
- 33 个 pytest 用例与 25 项 HTTP 冒烟脚本；示例响应存档；`.gitignore` / `.dockerignore`。

### ✅ 已验证（在本沙箱内真实执行）

- 样例构建可复现：多次构建关键 SHA 一致，完整仓库唯一基点确为 M6；
- 33 个自动化测试全部通过（含浅历史误判白盒/扫描、额度用尽、API 与 /docs 枚举）；
- uvicorn 实跑 + 25 项冒烟全部通过，覆盖 0/5/6 预算结局与错误码；
- 实测并绕过两个浅克隆陷阱：本地路径克隆忽略 `--depth`、`--deepen` 不按端隔离；
- `docker-compose.yml` YAML 解析通过；所有 Python 文件 `compileall` 通过；
  构建脚本 `--target` 参数实测可用。

### ⏳ 待完成 / 已知限制

- **本沙箱无 Docker 运行时**（无 `docker`/`podman`/daemon/socket），
  尚未实际执行 `docker compose up --build`；Dockerfile/Compose 需在有 Docker 的环境
  做一次真实构建与启动核对（应用代码已用等价的本机 uvicorn 验证）。
- 额度分配目前为固定“目标端优先轮询”；尚未提供调用方自定义分配比例/策略的参数。
- 对**交叉合并导致的多个合并基点**（criss-cross）当前策略是保守判 `unverified`
  并建议全量；后续可在取全相关历史后返回全部基点或进一步消歧。
- 服务未加鉴权、限流与请求并发上限；当前定位为 CI 内网/本地辅助服务。
- `/docs` 的 Swagger UI 静态资源默认走 CDN；完全离线的浏览器环境可改为挂载本地 swagger 资源。
- 容器内以 root 运行；生产化时可加非 root 用户与只读根文件系统等加固。
- 尚未把 `changed_files` 进一步映射为具体测试用例（本次需求只要求返回改动文件与选测依据）。

---

## 目录结构

```text
.
├── app/
│   ├── main.py            # FastAPI 路由、OpenAPI 枚举定制、首页
│   ├── config.py          # 环境变量配置（SAMPLE_REPO_PATH / QUERY_WORKROOT）
│   ├── schemas.py         # 响应 Pydantic 模型
│   ├── gitops.py          # 浅克隆、按层补取、shallow 对账、基点核验、diff
│   ├── fixture.py         # 确定性合并提交样例构建器
│   └── web/index.html     # 中文查询页
├── scripts/
│   ├── build_sample_repo.py  # 样例构建 CLI（Docker 构建期调用）
│   └── smoke_check.py        # 运行中服务的端到端冒烟
├── tests/                 # 33 个 pytest 用例（conftest 自建临时样例）
├── examples/              # verified / unverified 真实响应样例
├── data/sample-repo/      # 本地构建出的 Git 样例（gitignore，镜像内 /data/sample-repo）
├── Dockerfile
├── docker-compose.yml
├── requirements.txt / requirements-dev.txt
├── .gitignore / .dockerignore
└── README.md
```
