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

> **第二轮修复（成批更新 / 固定后推进）**：在上述流程之上，查询现在把两端
> SHA 对取自**同一次 ref 扫描 + 相邻快照一致确认**的同一时刻分支状态；
> 分支持续成批变动、无法取得一致快照时，GET 与 POST 都返回
> **`503 branch_state_conflict`（`retryable=true` + `Retry-After`）**。
> 两端一旦固定，即使分支随后继续推进，也严格按这对 SHA 查询：深度 1 浅克隆
> 之后会对缺失的固定端点做**精确 SHA 锚定补取**（`fetch_log` 中
> `phase="anchor", layer=0`，逐端记账、不占用层数额度），原提交仍在源库就
> 一定按对完成；原提交已被重写/回收则返回 `unverified` 并建议全量测试，
> 不再因浅仓缺原提交而 502。详见
> [“成批更新与固定后推进”一节](#成批更新与固定后推进第二轮修复)。
> 新增 `tests/test_concurrency.py`（10 个用例，全套 **43 passed**）与
> `scripts/verify_batch_updates.py`（真机 uvicorn 端到端 **20/20**）。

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
python3 -m pytest tests/ -q                 # 43 passed（含 test_concurrency.py 10 个）
python3 scripts/smoke_check.py              # 对正在运行的服务做 29 项端到端断言
# 成批更新 / 固定后推进专项：脚本自建隔离样例并自行拉起 uvicorn，20 项断言
python3 scripts/verify_batch_updates.py     # 默认 127.0.0.1:8011，可传端口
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

## 成批更新与固定后推进（第二轮修复）

第一轮实现已经在受理时用两次 `git rev-parse` 固定分支 SHA，但真实成批更新
（一个批处理作业先后推进 `main` 与 `feature/login`）会让这两次解析落在
**不同时刻**；而固定与浅克隆之间、克隆与补取之间分支也可能继续前进。
本轮针对题目指出的两类故障做了根治。

### 故障一：混用新旧 SHA，误报“没有改动”

- **根因**：`pin_branch(target)` 与 `pin_branch(source)` 是两个独立 git
  进程，中间没有任何同时刻性保证；批更新落在两次解析之间时，拿到的是
  `(新 T, 旧 F)` 这类从未在同一分支状态中共存的混合对。极端情况下两端
  解析到同一 SHA（例如批处理把两分支指向同一提交），旧代码的
  “两端相同 → 空 diff” 捷径会返回 **0 个改动文件**的假结论。
- **修复（`MergeBaseResolver.pin_pair`）**：
  1. 用**一次** `git for-each-ref --format=… refs/heads/<t> refs/heads/<s>`
     在单个 git 进程的同一次 ref 扫描中解析两端（`%09` 分隔；注意
     for-each-ref 不认 `%x09`，已实测修正）；
  2. 要求**相邻两次快照返回完全相同的 SHA 对**才受理——这证明观察窗口内
     两个 ref 静止，被接受的一对确实在同一时刻共存；
  3. 不一致说明批更新正在进行，按 `25ms × 2^(轮次-1)`（上限 500ms，
     可用 `PIN_RETRY_BASE_MS` / `PIN_MAX_ATTEMPTS` 调）退避重试，默认
     最多 8 轮；
  4. 每轮都在变（持续冲突）则抛 `BranchStateConflictError`，GET/POST 统一
     映射为 **HTTP 503**：
     ```json
     {"detail": {"error": "branch_state_conflict", "retryable": true,
                 "message": "…无法取得同一时刻的两端 SHA 对…",
                 "attempts": 8, "observations": [ … ]}}
     ```
     响应带 `Retry-After: 1`。CI 侧用相同分支名重试即可；自定义查询页对
     503 提供“重试查询”按钮。
- 一旦受理成功，后续流程**只使用这对不可变 SHA**，不再按分支名重新解析。

### 故障二：固定后分支推进，浅仓缺原提交 → 502

- **根因**：浅克隆在固定之后才创建，`git clone --depth=1 --no-single-branch`
  取到的是**克隆时刻的各分支尖**（可能已是更新的 SHA）；若受理的旧端点
  不在克隆对象库中，第一层 `git cat-file commit <pinned-sha>` 直接失败，
  被映射成 502。已用确定性脚本复现：固定 `T=3edbb04a` / `F=0dea05d7`
  后把两端各推进一个提交，新浅克隆边界是新尖，两个旧固定 SHA 均
  `present=False`，`cat-file` rc=128。
- **修复（端点锚定 `_anchor_endpoints` / `_fetch_anchor_record`）**：
  1. 克隆后、逐层补取前，逐端检查固定 SHA 是否存在；缺失则对**该端**发起
     一次真实 `git fetch --no-tags --depth=1 file://<sample> <pinned-sha>`
     （`phase="anchor", layer=0`，逐端一条 `FetchRecord`，`seq` 与层记录
     连续编号），随后照常做 `.git/shallow` 边界对账；
  2. 样例构建器对源库设置了 `uploadpack.allowReachableSHA1InWant` 与
     `allowAnySHA1InWant`（Docker 镜像内烤入的样例同样带此配置），
     前向推进后的旧固定提交仍是当前尖的祖先，精确 SHA 可取；
  3. **锚定不占用 `budget` 层数**：`budget` 仍只约束从固定端点起算的
     祖先代层数；锚定 fetch 计入 `supplemental_fetch_count` 与
     `fetch_log`，账目照实（例如固定后两端各推进一次时，`budget=6` 的
     标准答案是 **2 次锚定 + 6 次逐层 = 8 次真实 fetch**，层数仍 3/3）；
  4. 若锚定 fetch 的 stderr 命中 `not our ref` / `unadvertised object`
     等标记，说明原提交已不在源库（强制推送/历史重写/GC 回收），转为
     **HTTP 200 `status="unverified"`**：`reason` 与 `verification.blockers`
     说明固定提交不可得、建议重新查询或跑全量测试，而不是 502。
- **可选显式固定参数**：GET 增加 `target_sha` / `source_sha`（40 位
  十六进制，必须同时给），POST JSON 支持同名字段。服务会先在源库核验
  SHA 是真实提交，再按该对执行同一管线。这让“固定后推进”可以通过 HTTP
  确定性复现/对账，也方便 CI 把受理到的 SHA 显式回传。

### 响应契约增量

- 顶层新增 `pinning`：`strategy`、`same_instant`、`pin_attempts`、
  `max_attempts`、`pin_wait_ms`、`changed_observations[]`、
  `anchor_fetch_count`、`endpoint_presence{target,source}`、`conflict`。
- `deepening.fetch_log[]` 每条新增 `phase`（`anchor` | `layer`，旧客户端
  忽略未知字段即可）；锚定记录 `layer=0`。
- 错误映射新增：持续冲突 → **503 `branch_state_conflict`（retryable）**；
  显式 SHA 只给一个/格式非法 → 422；显式 SHA 在源库不存在 → 404
  `unknown_branch`；既有 404/422/502 语义不变。
- 业务结论语义不变：查实唯一基点返回 M6 与 `diff --name-status M B`
  改动文件；查不实返回中文原因、阻断项与 `run_full_test_suite` 建议，
  业务结果一律 HTTP 200（冲突/参数/基础设施类错误除外）。

### 本轮实测（本沙箱真实执行）

- `python3 -m pytest tests/ -q` → **43 passed**：原 33 个用例全部保持绿色；
  新增 `tests/test_concurrency.py` 10 个用例覆盖同一时刻固定协议、
  冲突耗尽（白盒快照驱动，确定性）、真实后台成批线程、固定后推进的
  解析器级账目（2 锚定 + 6 层 = 8 fetch、seq 1..8）、固定提交缺失的
  unverified 兜底、GET/POST 显式 SHA 端到端、SHA 参数校验、503 映射
  （含 `Retry-After`）、真实 ref 风暴不产生 5xx、并发成批压力下基点恒为
  M6。该文件连续重复 3 轮全部通过。
- `python3 scripts/smoke_check.py http://127.0.0.1:8000`（本机 uvicorn
  跑更新后的应用 + 原始样例）→ **29/29 PASS**，含新增的 pinning/phase/
  显式 SHA 断言；`examples/response-verified.json`、
  `examples/response-unverified.json` 已用新契约重新生成。
- `python3 scripts/verify_batch_updates.py 8012`（脚本自建隔离样例并自行
  拉起 uvicorn）→ **20/20 PASS**，关键实测输出：
  - A：固定 `3edbb04a`/`0dea05d7` 后两端各推进（新尖 `e683bf6e`/
    `f43259c3`），带显式旧 SHA 的 GET 与 POST 均 200 `verified` M6
    `e2393ff9`，改动恰为原 5 个登录文件，账目 `2 anchor + 6 layer = 8`；
  - B：推进后直接按分支名 `budget=6` → 200 `unverified`（新尖多了代，
    6 层不够，证明不会误报）；`budget=30` → 200 `verified` M6；
  - C：4 轮成批更新后台线程与 6 个并发 GET/POST（budget=30）重叠，
    结果 `[GET 200 verified, POST 200 verified] ×3`，无 502/500，
    每个答案基点都是 M6 且含登录文件；
  - D：120 个 commit-tree 对象池驱动的 ref 风暴（实测 683 次切换）期间，
    GET 与 POST `budget=0` 均返回 **503** 且 `retryable=true`、
    `error=branch_state_conflict`、`Retry-After: 1`；风暴停止并恢复
    分支尖后，`budget=30` 查询恢复 `verified` M6；
  - E：`/docs` 200 且含 Swagger UI，`/openapi.json` 含
    `target_sha`/`source_sha` 参数与分支枚举。
- `docker-compose.yml` 已通过 YAML 解析校验并补充 `PIN_MAX_ATTEMPTS` /
  `PIN_RETRY_BASE_MS`；Docker 构建期命令
  `python scripts/build_sample_repo.py --target <dir>` 实测可复现关键 SHA。
  本沙箱仍无 `docker`/`podman`/daemon/socket 且无 root/sudo，无法实际
  `docker compose up`；容器内执行的就是已逐项验证的同一套
  uvicorn + 样例构建步骤（见“待完成”）。

---

## API 一览

| 方法与路径 | 作用 |
| --- | --- |
| `GET /healthz` | 健康检查 + 样例仓库是否就绪 + 分支列表 |
| `GET /api/v1/branches` | 样例分支（name/sha/subject） |
| `GET /api/v1/resolve?target_branch=&source_branch=&budget=[&target_sha=&source_sha=]` | 查询（/docs 表单使用；后两个 SHA 可选） |
| `POST /api/v1/resolve` | 同功能 JSON 受理（body 同样支持可选 `target_sha`/`source_sha`） |
| `GET /` | 零依赖中文查询页（原生 JS，含 503 重试按钮） |

业务结果即使“查不实”也返回 **HTTP 200**，用 `status` 区分
`verified` / `unverified`；分支不存在/显式 SHA 不在源库为 404，
额度越界/类型错误/SHA 参数不完整或格式错为 422，git 故障为 502，
**两端在固定窗口内持续变动、拿不到同一时刻 SHA 对为 503
`branch_state_conflict`（`retryable=true`，带 `Retry-After`，应重试）**。

`unverified` 响应会携带 `reason`（含两端层数、fetch 次数与具体阻断点）、
`verification.blockers` 和 `recommendation="run_full_test_suite"`。

---

## 验证记录（收尾核对）

### 自动化测试：`python3 -m pytest tests/ -q` → **43 passed**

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
- `tests/test_concurrency.py`（10，本轮新增，连跑 3 轮稳定）：
  - 静态仓库 `pin_pair` 两次快照确认同一 SHA 对；白盒驱动快照持续变化时
    耗尽 4 轮抛 `BranchStateConflictError`（`retryable=True`、观测逐条入账）；
  - 真实后台线程成批提交两端时，固定要么返回真实存在的一致对、要么抛可重试冲突；
  - **固定后推进（解析器级确定性）**：先固定原始 T/F，两端各推进一次后
    `resolve_pair(pair, 6)` 仍按旧对查实 M6、返回原 5 文件，账目为
    `2 anchor(phase=anchor,layer=0) + 6 layer`、`supplemental_fetch_count=8`、
    `seq=1..8` 连续、层数仍 3/3；
  - 固定 SHA 在源库不可取时返回 `unverified` + 全量建议而非异常；
  - HTTP 层：显式旧 SHA（先推进仓库）的 GET/POST 均 200 verified M6 且 8 fetch；
    SHA 参数单给/格式错 → 422，未知 SHA → 404；冲突异常映射 GET/POST 均
    **503 + `retryable` + `Retry-After: 1`**；真实 ref 风暴下不出现 502/500；
    有限成批更新并发压力下 6 个 GET/POST 全部 200 verified M6 且含登录文件。

### 真机 HTTP 冒烟：`python3 scripts/smoke_check.py` → **29/29 PASS**

对本机 `uvicorn app.main:app`（默认指向 `/workspace/data/sample-repo`）实测：
`/docs` 与 OpenAPI 枚举、budget=0/5/6 三种结局、账目数字（含新增
`pinning` 报告与 `fetch_log.phase`）、改动清单、POST 对等、显式 SHA 对查询、
单 SHA 参数 422、404/422 全部符合预期。两份真实响应（已按新契约重新生成）
保存在 [`examples/`](examples/)。

### 成批更新专项端到端：`python3 scripts/verify_batch_updates.py` → **20/20 PASS**

脚本自建隔离样例与工作目录、自行拉起 uvicorn（端口可传），覆盖
“固定后推进（显式 SHA 的 GET/POST）→ 推进后分支名查询的额度语义 →
并发成批更新压力 → 持续 ref 风暴的 503 可重试 → 风暴后恢复 → /docs 契约”
全链路；完整实测摘录见上文[“成批更新与固定后推进”](#成批更新与固定后推进第二轮修复)。

### 预算—结局对照表（内置样例，轮询 target 先；未发生固定后推进时）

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
- `/docs` 参数按样例真实分支名注入 `enum` 下拉与默认值（`main` / `feature/login` / `budget=8`），
  并新增可选 `target_sha`/`source_sha` 显式固定参数（GET 与 POST 对等）；
- **成批更新安全（本轮）**：`pin_pair` 单次 `for-each-ref` 同扫两端 + 相邻快照一致确认 +
  指数退避重试；持续冲突返回 503 `branch_state_conflict`（`retryable` + `Retry-After`）；
- 每次请求把两端固定为同一时刻的不可变完整 SHA 对；私有临时目录中的**真实 depth-1
  `file://` 浅克隆**（含 shallow 校验）；
- **固定后推进（本轮）**：克隆后按固定 SHA 逐端锚定补取缺失端点（`phase=anchor/layer=0`，
  逐端记账、不占层数额度）；原提交仍在源库即严格按该 SHA 对完成查询，原提交不可得则
  `unverified` + 全量测试建议（不 502）；
- 两端合计层数额度 + 轮询逐层补取，按父提交代 SHA `fetch --depth=1`，
  逐端逐次记录层数、阶段与真实 fetch 次数（`fetch_log` 含 `phase`）；
- `.git/shallow` 边界对账；git + 内置 DAG 双重唯一基点核验；
  不满足时返回中文原因、阻断项与“跑全量测试”建议；
- 核验通过后返回基点信息、`name-status` 改动文件（含重命名识别）与增删统计；
- 确定性、含两个合并提交的本地 Git 样例构建器（`app/fixture.py` +
  `scripts/build_sample_repo.py`，构建镜像时执行，也可本地生成 `data/sample-repo`；
  源库预置 SHA-in-want 以便按固定 SHA 锚定）；
- Dockerfile（`python:3.11-slim` + git + 烤入样例 + healthcheck）与 `docker-compose.yml`
  （含 `PIN_MAX_ATTEMPTS` / `PIN_RETRY_BASE_MS` 调参）；
- **43 个 pytest 用例**（含 `tests/test_concurrency.py` 10 个成批更新/固定后推进用例）、
  **29 项 HTTP 冒烟脚本**与 **20 项成批更新专项端到端脚本**；示例响应存档；
  `.gitignore` / `.dockerignore`。

### ✅ 已验证（在本沙箱内真实执行）

- 样例构建可复现：多次构建关键 SHA 一致，完整仓库唯一基点确为 M6；Docker 构建期
  `build_sample_repo.py --target` 命令实测通过；
- **43 个自动化测试全部通过**（原 33 个零回归 + 新增 10 个），并发用例连跑 3 轮稳定；
- uvicorn 实跑 + **29 项冒烟全部通过**，覆盖 0/5/6 预算结局、新 pinning/phase 契约、
  显式 SHA 对等与错误码；
- **`scripts/verify_batch_updates.py` 真机端到端 20/20**：确定性“固定后推进”GET/POST
  按旧 SHA 对查实 M6（2 锚定 + 6 层 = 8 fetch）、并发成批 6 请求全 verified、
  683 次 ref 切换的持续风暴下 GET/POST 均 503 retryable 且带 `Retry-After`、
  风暴后恢复 verified；
- 实测并绕过两个浅克隆陷阱：本地路径克隆忽略 `--depth`、`--deepen` 不按端隔离；
  并实测修复了第三个坑：固定 SHA 可能不是克隆时的分支尖，必须显式按 SHA 锚定；
- `docker-compose.yml` YAML 解析通过；所有 Python 文件 `compileall` 通过。

### ⏳ 待完成 / 已知限制

- **本沙箱无 Docker 运行时**（无 `docker`/`podman`/`dockerd`/daemon socket，
  无 root/sudo、无 `newuidmap`），仍未实际执行 `docker compose up --build`；
  Compose YAML 与 Dockerfile 的每一步（依赖安装、样例构建、uvicorn 启动、healthcheck）
  均已用本机等价命令真实验证，需在有 Docker 的环境做一次最终构建/启动核对
  （`docker compose up --build` 后跑 `python3 scripts/smoke_check.py` 与
  `python3 scripts/verify_batch_updates.py`）。
- 持续冲突当前映射为 **503**（语义为“暂时无法取得一致快照、可重试”）；若上游 CI
  约定更偏向 409 Conflict，可在 `app/main.py` 的 `BranchStateConflictError` 映射处
  调整状态码（响应体 `error/retryable` 契约不变）。
- 固定协议的重试轮次/退避基数默认 8 轮 / 25ms（最坏约 2s 才返回 503）；
  超高频率持续批更新场景可经 `PIN_MAX_ATTEMPTS`、`PIN_RETRY_BASE_MS` 调小以更快失败，
  或在 CI 侧对 503 做指数退避重试。
- 额度分配目前为固定“目标端优先轮询”；尚未提供调用方自定义分配比例/策略的参数。
- 对**交叉合并导致的多个合并基点**（criss-cross）当前策略是保守判 `unverified`
  并建议全量；后续可在取全相关历史后返回全部基点或进一步消歧。
- 服务未加鉴权、限流与请求并发上限；当前定位为 CI 内网/本地辅助服务。
- `/docs` 的 Swagger UI 静态资源默认走 CDN；完全离线的浏览器环境可改为挂载本地 swagger 资源。
- 容器内以 root 运行；生产化时可加非 root 用户与只读根文件系统等加固。
- 尚未把 `changed_files` 进一步映射为具体测试用例（本次需求只要求返回改动文件与选测依据）。
- 本轮未创建 git 提交（按约定仅在用户明确要求时提交）；所有改动均在工作区，
  含新增 `tests/test_concurrency.py`、`scripts/verify_batch_updates.py` 与 README/示例更新。

---

## 目录结构

```text
.
├── app/
│   ├── main.py            # FastAPI 路由、OpenAPI 枚举/SHA 参数、503 冲突映射、首页
│   ├── config.py          # 环境变量配置（仓库路径/工作目录/预算/固定重试）
│   ├── schemas.py         # 响应 Pydantic 模型（pinning、fetch phase、可选 SHA）
│   ├── gitops.py          # 同一时刻固定、浅克隆、端点锚定、按层补取、核验、diff
│   ├── fixture.py         # 确定性合并提交样例构建器（含 SHA-in-want 配置）
│   └── web/index.html     # 中文查询页（pinning/锚定账目、503 重试）
├── scripts/
│   ├── build_sample_repo.py      # 样例构建 CLI（Docker 构建期调用）
│   ├── smoke_check.py             # 运行中服务的 29 项端到端冒烟
│   └── verify_batch_updates.py    # 成批更新/固定后推进专项 20 项 E2E（自拉 uvicorn）
├── tests/                 # 43 个 pytest 用例（conftest 自建临时样例）
│   │   ├── test_api.py            # 12：HTTP/OpenAPI/错误码
│   │   ├── test_gitops.py         # 17：浅克隆/补取/核验/预算扫描
│   │   ├── test_fixture_topology.py  # 4：样例拓扑
│   │   └── test_concurrency.py    # 10：同刻固定/冲突 503/固定后推进/并发成批
├── examples/              # verified / unverified 真实响应样例（新契约重新生成）
├── data/sample-repo/      # 本地构建出的 Git 样例（gitignore，镜像内 /data/sample-repo）
├── Dockerfile
├── docker-compose.yml
├── requirements.txt / requirements-dev.txt
├── .gitignore / .dockerignore
└── README.md
```
