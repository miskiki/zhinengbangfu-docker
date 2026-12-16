# 智能帮扶匹配系统 · 模型部署资源配置方案（GPU 版 / 纯 CPU 版）

> 适用版本：aid-match-sys v1.18.x　编制日期：2026-12-16
> 测算依据：当前线上代码与配置（`backend/app/config.py`、`deploy/.env.example`）、当前政策库 9,390 条措施（每措施 1 条向量，维度 2560）、批处理 50 户（20+20+10）验收口径（单户 ≤ 8s、50 户 ≤ 90s、6 对话槽位）。

---

## 一、结论摘要

| 问题 | 结论 |
|---|---|
| 不用 Rerank 会不会掉精准率？ | **不会掉召回率、资格判定与硬排除结果**；只影响「已通过核验的 2~4 条候选项之间的先后顺序」。对「错推/漏推」影响很小，对「推荐表前列排序（首推是否最贴切）」有中等影响。预算紧张时，**Rerank 是三个模型里最应该先砍的**，系统自带 RRF 兜底，不会报错、不会丢政策。 |
| GPU 方案要多少资源？ | **默认 1 张 24GB 卡即可**（RTX 4090 24G / L4 24G / A10 24G；速度优先 RTX 5090 32G）。主力对话模型改为 **Qwen3.5-9B（Q4，约 8.8GB）**：配嵌入 4B（4.2GB）+ 重排 4B（3.6GB）合计约 **16.6GB**；配 0.6B 嵌入 + 0.6B 重排约 12.4GB；关重排 + 4B 嵌入约 13.0GB，16GB 卡也能跑。百度开源 MoE 为 **ERNIE-4.5-21B-A3B**（21B 总参 / 3B 激活，Q4 约 16GB），配 0.6B 嵌入约 18.0GB，24GB 卡可放。**35B-A3B 才需要 48GB 卡，默认不再推荐**。 |
| 纯 CPU 方案怎么配？ | 对话换 **Qwen3.5-9B（Q4_K_M，约 6GB）**（或沿用已验证的 Qwen3.5-4B），向量换 **Qwen3-Embedding-0.6B（Q8，1024 维，约 0.64GB）**，**关闭 Rerank**；整机：双路 64 核 / 256GB DDR5（满 8 通道）/ 2TB SSD / 无 GPU。能跑通、稳定，但单户约 1~2 分钟、50 户批量约 1~1.5 小时，**达不到 8s / 90s 验收线**，只适合演示、低频或夜间批处理。 |

---

## 二、去掉 Rerank 对系统精准率的影响评估

### 2.1 重排在链路中的真实位置

系统匹配主链路（v1.14+）：

```text
规则预解析 + LLM 抽取甄别
   → 跨户合并嵌入 + 三路混合召回（结构/关键词/向量，RRF 融合 + 领域特征加权）
   → 确定性三值规则引擎（TRUE / FALSE / UNKNOWN，FALSE 直接淘汰）
   → 统一业务守卫 + 规则 2/3 硬过滤 + 同族折叠
   → LLM 在线对症研判（FIT / PARTIAL / MISFIT，MISFIT 只降级为「参考」不删除）
   → 【Rerank 重排】← 仅此一步用到重排模型
   → 1:1 对齐归因 + 推荐表输出
```

从代码（`recommender_service.py`）看，重排的作用范围被严格限制：

1. **只排「有竞争」的桶**：仅对资格核验后的两个桶（`priority_tier == 0` 核心刚需桶、其余桶）中 **条目数 ≥ 2** 的桶送排；不足 2 条直接 `SKIPPED_NOT_NEEDED`。
2. **每户最多 4 条**：`RERANKER_MAX_DOCS_PER_FAMILY=4`，文档只保留「政策名 + 补助摘要 + 1 条最具区分度的匹配依据」（≤ 85 字），不送全文。
3. **只改顺序，不改成员**：桶内最终分 = `0.75 × 重排归一化分 + 0.25 × 原融合分`，只重写 `_final_score`，**不新增、不删除任何政策**；核心刚需桶锁定不跌出建议表。
4. **天然兜底**：重排超时、掉线、返回分数条数不匹配时，自动回退 `HYBRID_RRF_FALLBACK`（三路 RRF 倒数秩融合 + 领域多维特征加权），不报错、不丢结果，且有对应单测覆盖。

### 2.2 分维度影响拆解

| 维度 | 是否受「不用 Rerank」影响 | 说明 |
|---|---|---|
| 政策召回（是否找得到） | **否** | 召回由三路混合检索 + RRF 决定，重排在下游，不参与召回 |
| 资格准入 / 硬性排除（规则 1/2/3） | **否** | 由确定性规则引擎与业务守卫决定，重排无权翻案 |
| 错推 / 漏推（对症性） | **影响很小** | 语义对症主要由 LLM 对症研判（FIT/PARTIAL/MISFIT）把关；MISFIT 只降级不删除；仅当单户候选超过 16 条时，进入研判的 top-16 截断顺序会略有变化 |
| 推荐表排序 / 首推项是否最贴切 | **有中等影响** | 桶内 2~4 条相似候选中，失去 cross-encoder 的「家庭画像 × 政策语义」细粒度比较，退化为 RRF + 领域规则排序 |
| 系统稳定性 / 耗时 | **正向** | 少一个模型服务，省 3.6GB 显存；每户少 0.2~0.6 秒重排耗时与一次模型调用 |

### 2.3 量化预期

- 机制上属于 **排序级影响（Ranking）**，不是 **召回级影响（Recall）**。
- 按同类 RAG 工程经验，去掉 cross-encoder 重排后 Top-3 排序命中率通常相对下降约 5%~15%；但本系统重排只作用于「已过滤后的 2~4 条」，且权重 0.75/0.25、核心刚需桶锁定，**实际影响处于该区间下限（约几个百分点的排序指标）**，错推/漏推基本不变。
- 上述为经验估计，**最终以你们自己的 50 户样本 A/B 实测为准**（方法见 2.4）。

### 2.4 建议与 A/B 验证方法

**三档取舍（按预算从紧到宽）：**

| 档位 | 做法 | 显存成本 | 适用 |
|---|---|---|---|
| A. 直接关闭 | `.env` 设 `ENABLE_POST_QUALIFICATION_RERANK=false`，重启后端（或批量接口传 `use_online_rerank=false`） | 0 | 预算最紧；只关心「推全、不推错」，对表内顺序不敏感 |
| B. 轻量重排（折中，推荐） | 换 **Qwen3-Reranker-0.6B**（Q8_0 约 0.64GB，运行时约 2GB，GPU 或 CPU 均可跑） | 约 2GB | 想保留大部分排序收益又不想花 4B 的成本；网关已兼容 Qwen 系 reranker 的 logprobs 打分协议 |
| C. 保留 4B | 现状 Qwen3-Reranker-4B（Q4_K_M） | 约 3.6GB | 追求最佳排序，24GB 卡放组合①（合计 16.6GB）仍有余量 |

**A/B 实测步骤（用系统自带验收脚本）：**

```powershell
# 1) 有重排基线（当前配置）
python backend/scripts/live_acceptance_eval.py --round 1 --sample-size 10 --save-baseline r1_with_rerank.json

# 2) 关闭重排（改 .env 后重启后端），对比差异
python backend/scripts/live_acceptance_eval.py --round 1 --sample-size 10 --compare-baseline r1_with_rerank.json
```

对比输出中的 `Top-3 priority reorder` 差异、建议表顺序与 `reranker_mode` 字段（`ONLINE_RERANKER` / `HYBRID_RRF_FALLBACK` / `DISABLED`）；同时观察 `pipeline_trace.models_used` 确认未发生降级回退。

> 重要提醒：**纯 CPU 方案里真正影响精准率的不是「去掉 Rerank」，而是对话模型从 35B 级降到 10B 以内、向量从 4B 降到 0.6B 带来的抽取与对症研判质量下降。** 所以 CPU 方案应优先保住对话模型（选 9B 而不是 4B）、保留 LLM 对症研判，并务必调大超时阈值（见 4.4），避免因超时静默降级成「纯规则模式」——那才是精准率断崖式下跌的原因。

---

## 三、方案一：GPU 推理方案（按模型规模分档，默认 9B + 24GB 卡）

### 3.1 为什么把主力从 35B-A3B 降到 9B（或 ERNIE-21B-A3B）

- **当前线上激活的对话模型本来就是 Qwen3.5-4B（Q5_K_M，192.168.10.28:8099）**，35B-A3B 只是历史测试配置且当前不可用。既然 4B 都能跑通验收，9B 已是一档升级，35B-A3B 对预算有限的项目属于过度配置。
- 三个候选主力均支持 llama.cpp GGUF + OpenAI 兼容协议：

| 候选 | 参数 | Q4 权重 | 32k KV | 运行时合计 | 特点 | 适配建议 |
|---|---|---|---|---|---|---|
| **Qwen3.5-9B（10B 以内，默认推荐）** | 9B Dense | 6.0GB | 约 1.8GB | **约 8.8GB** | 10B 内质量最稳，结构化抽取与指令遵循好；同系列 4B 已在线上验证 | 直接可用，网关零改动 |
| **ERNIE-4.5-21B-A3B（百度开源 MoE）** | 21B 总参 / 3B 激活 | 13.2GB | 约 1.8GB | **约 16.0GB** | 中文强（官方 Base 口径 C-Eval 88.0 / CMMLU 86.2，与 Qwen3-30B-A3B 同级）；3B 激活解码快；Apache 2.0 | 可用，建议先做 10 户 A/B 验证结构化输出；用 Instruct/PT 非思考版 |
| Qwen3.5-35B-A3B（上一版方案） | 35B / 3B 激活 | 22.0GB | 2.7GB | 26.2GB | 质量上限最高 | 仅当 9B/ERNIE 在 50 户实测不达标再上，需 48GB 卡 |
| Qwen3.5-4B（现状同款） | 4B Dense | 3.1GB（Q5） | 约 1.0GB | 约 5.0GB | 最快最省，交互体验好 | 交互对话/最低配 |

> **关于“百度 MoE 15B”**：百度官方开源的 ERNIE 4.5 系列里没有 15B 这一档，实际是 **ERNIE-4.5-21B-A3B**（21B 总参 / 3B 激活；另有 VL-28B-A3B 多模态版）。网上流传的“ERNIE 4.5-MoE-15B（30B 总参 / 15B 激活）”不在百度官方发布清单内，采购前务必以官方模型卡为准；本文按 ERNIE-4.5-21B-A3B 测算。

### 3.2 显存测算（32k 总上下文池 / 6 槽位，Q4_K_M 量化）

固定配套三选一：
- 嵌入 A：Qwen3-Embedding-4B Q4_K_M（2560 维）≈ **4.2GB**（8k ctx）——沿用现有索引，**无需重建**
- 嵌入 B：Qwen3-Embedding-0.6B Q8_0（1024 维）≈ **2.0GB**（8k ctx）——需重建索引
- 重排 A：Qwen3-Reranker-4B Q4_K_M ≈ **3.6GB**（4k ctx）；重排 B：Qwen3-Reranker-0.6B Q8 ≈ **1.6GB**；或关闭（0GB）

| 组合 | 对话 | 嵌入 | 重排 | 合计显存 | 16GB 卡 | 24GB 卡 | 32GB 卡 |
|---|---|---|---|---|---|---|---|
| ① 9B + 嵌入4B + 重排4B | 8.8 | 4.2 | 3.6 | **16.6GB** | 装不下 | 69% ✓ 推荐 | 52% ✓ |
| ② 9B + 嵌入4B + 关重排 | 8.8 | 4.2 | 0 | **13.0GB** | 81% 偏紧 | 54% ✓✓ | 41% ✓ |
| ③ 9B + 嵌入0.6B + 重排0.6B | 8.8 | 2.0 | 1.6 | **12.4GB** | 78% ✓ | 52% ✓✓ | 39% ✓ |
| ④ 9B + 嵌入0.6B + 关重排 | 8.8 | 2.0 | 0 | **10.8GB** | 68% ✓ | 45% ✓✓ | 34% ✓ |
| ⑤ ERNIE-21B + 嵌入4B + 关重排 | 16.0 | 4.2 | 0 | **20.2GB** | 装不下 | 84% 偏紧 | 63% ✓ 推荐 |
| ⑥ ERNIE-21B + 嵌入0.6B + 关重排 | 16.0 | 2.0 | 0 | **18.0GB** | 装不下 | 75% ✓ 推荐 | 56% ✓ |
| ⑦ ERNIE-21B + 嵌入0.6B + 重排0.6B | 16.0 | 2.0 | 1.6 | **19.6GB** | 装不下 | 82% 可接受 | 61% ✓ |
| ⑧ ERNIE-21B + 嵌入4B + 重排4B | 16.0 | 4.2 | 3.6 | **23.8GB** | 装不下 | 装不下 | 74% ✓ |
| ⑨ 4B + 嵌入4B + 重排4B（最低配） | 5.0 | 4.2 | 3.6 | **12.8GB** | 80% ✓ | 53% ✓✓ | 40% ✓ |

**结论：**
- **默认推荐 24GB 单卡**：组合①（9B 全配，69%）或组合⑥（ERNIE-21B + 0.6B 嵌入，75%）都留 25%~31% 余量，稳定。
- **最低 16GB**：组合②③④⑨可用（68%~81%），但余量小，不适合再开大上下文或并发尖峰；**不推荐 16GB 跑 ERNIE-21B**（权重+KV 已约 16GB）。
- **32GB（RTX 5090 32G 等）**：组合⑤⑦⑧都舒适，且 5090 带宽 1792GB/s，50 户批量更容易压进 90s；适合“ERNIE-21B + 保留 4B 嵌入/重排”或速度优先场景。
- **48GB 不再需要**：只有回到 35B-A3B 或想跑 Q8 才需要。上下文口径提醒：上表按 llama.cpp `--ctx-size 32768 --parallel 6`（6 槽共享 32k 总池）估算；若 vLLM 要求 6 路各自独占 32k，KV 按 6 倍预留，9B 需升 32GB 卡、ERNIE-21B 需升 48GB 卡。

### 3.3 服务器配置表（GPU 方案 · 默认 24GB 卡，提甲方）

| 类别 | 配置项 | 推荐规格 | 说明 |
|---|---|---|---|
| GPU | 加速卡 | **1 × 24GB**：NVIDIA L4 24GB（72W 低功耗、7×24 设计）或 RTX 4090 24GB（速度优先）；预算允许选 **RTX 5090 32GB** | 组合①③④⑥⑦适用；ERNIE-21B + 4B 嵌入/重排、或必须压进 90s 批量选 32GB |
| CPU | 处理器 | 16 核 32 线程 x86_64（如 2× Xeon Silver 4310 或 1× Xeon Gold 6430 级别） | 仅承担 API、PostgreSQL、Redis、向量矩阵运算，不参与推理 |
| 内存 | 系统内存 | **64GB** DDR4/DDR5 ECC（最低 32GB） | 向量快照 9,390×2560 float32 ≈ 96MB（含 ORM 对象约 1GB），DB + 应用 + 缓存余量充足 |
| 存储 | 系统盘 / 数据盘 | **2TB NVMe SSD**（生产建议 2×960GB SSD RAID1） | 9B 方案模型文件约 10GB（ERNIE-21B 方案约 20GB）；DB + 政策原件 + 备份 + 日志 |
| 网络 | 网卡 | 1GbE × 2 | 局域网访问；模型服务仅监听内网 |
| 电源 | 电源 / UPS | 850W 电源（4090 方案）/ L4 可 550W；2kVA UPS | 24GB 卡功耗 72~450W，整机约 450~700W |
| 机箱 | 形态 | 2U/4U 机架式（或塔式工作站） | 需支持 GPU 与良好风道 |
| 软件 | 操作系统 | Ubuntu 22.04 / 24.04 LTS | Windows 亦可但生产推荐 Linux |
| 软件 | 驱动 / 运行时 | NVIDIA Driver 550+、CUDA 12.4+、Docker 24+ | llama.cpp CUDA 版；可选 vLLM 0.8+ |
| 软件 | 模型服务 | llama-server（CUDA）2~3 个实例：8081 对话 / 8083 嵌入 / 8084 重排（可选） | 与现有网关端口约定一致 |

**参考预算（2026-12 询价口径，仅供估算，以集成商报价为准）**：A10 24G 京东自营标价约 ¥2.7 万；RTX 4090 24G 涡轮卡约 ¥1.95~2.65 万；L4 24G 约 ¥1.8~2.5 万（渠道估价，需询价）；RTX 5090 32G 约 ¥3.5 万。整机（16 核 / 64GB / 2TB / 24GB 卡）约 **¥4~6 万**，比 48GB 方案省约 ¥1~2 万。

### 3.4 启动参数（llama.cpp）

```bash
# 对话（8081）——默认 9B；若换 ERNIE-4.5-21B-A3B 只替换模型文件与模型名
llama-server -m Qwen3.5-9B-Q4_K_M.gguf -ngl 99 -c 32768 -np 6 --cache-prompt \
  --host 0.0.0.0 --port 8081

# 嵌入（8083）：必须 --pooling last（Qwen3-Embedding 系要求）
llama-server -m Qwen3-Embedding-4B-Q4_K_M.gguf --embeddings --pooling last \
  -ngl 99 -c 8192 -b 2048 -ub 512 -np 4 --host 0.0.0.0 --port 8083

# 重排（8084，可选；不用则不启动，并在 .env 关闭）
llama-server -m Qwen3-Reranker-4B-Q4_K_M.gguf -ngl 99 -c 4096 -np 2 \
  --host 0.0.0.0 --port 8084
```

应用侧 `.env` 关键项：`CHAT_CONCURRENCY=6`、`PIPELINE_CONCURRENCY=10`、`EMBEDDING_CONCURRENCY=4`、`RERANKER_CONCURRENCY=2`、`MODEL_SLOT_AUTODETECT=true`、`EMBEDDING_DIMENSIONS=2560`（若换 0.6B 嵌入则改 1024 并重建索引）、`BATCH_REQUEST_BUDGET_SEC=45`、`ENABLE_POST_QUALIFICATION_RERANK=true`（不用重排则 `false`）；模型配置保持 `disable_thinking=true`。ERNIE-21B-A3B 只需在「模型设置」里把对话模型名改为对应 GGUF 名称，网关走 OpenAI 兼容协议，无需改代码。

### 3.5 性能预期（工程估算，以实测为准）

| 方案 | 24GB 卡（RTX 4090 24G / L4 24G） | 32GB 卡（RTX 5090 32G） |
|---|---|---|
| ① 9B + 嵌入4B + 重排4B | 4090：单户约 4~8s，50 户约 2~3 分钟；L4：单户 8~15s，50 户 4~7 分钟 | 单户 2~4s，50 户约 60~100s，接近验收线 |
| ⑥ ERNIE-21B-A3B + 0.6B 嵌入（3B 激活） | 4090：单户约 3~6s，50 户约 1.5~2.5 分钟；L4：单户 6~10s，50 户 3~5 分钟 | 单户 2~4s，50 户约 60~90s |
| ⑨ 4B + 嵌入4B + 重排4B（最低配） | 4090：单户 3~5s，50 户 1.5~2 分钟；L4：单户 6~10s，50 户 3~4 分钟 | 单户 2~3s，50 户约 50~80s |

- **单户 ≤8s 在 4090 上基本可满足；50 户 ≤90s 验收线在 24GB 卡上偏紧（更可能是 1.5~3 分钟）**。如果甲方必须卡 90s：选 RTX 5090 32G、或把批量验收口径放宽到 3 分钟、或回到 35B-A3B + 48GB 卡。上线前用 `python backend/scripts/live_acceptance_eval.py --round 2 --max-single-sec 8.0 --max-batch50-sec 90.0` 实测确认。
- **质量取舍**：9B 相比现网 4B 是净提升，多数抽取/研判场景够用；ERNIE-21B-A3B 中文理解更强、3B 激活速度快，但结构化输出稳定性建议先用 10 户样本做 A/B 对比再定主力。若两者都不达标，再考虑 35B-A3B + 48GB 卡。

### 3.6 选定组合配置：MiniCPM5-15B-A2.5B + Qwen3-Embedding-4B + Qwen3-Reranker-4B

**模型事实**：MiniCPM5-15B-A2.5B（OpenBMB，2026-12-03 开源，Apache 2.0）为纯文本 thinking MoE：15B 总参 / 2.5B 激活，28 层，160 路由专家 top-16 + 1 共享专家；GQA 32 Q 头 / 2 KV 头、头维 128 → **KV 仅 28KB/token**（32k 池 0.9GB，8k 仅 0.22GB）；原生上下文 512K。官方 GGUF 推荐量化 **Q3_gud**（路由专家 Q3_K、其余 Q4_K_M）约 6.8GB，另有 **Q4_K_M** 9.12GB。

**显存测算（32k 总上下文池 / 6 槽位）：**

| 组件 | 量化 | 权重 | KV | 运行时开销 | 小计 |
|---|---|---|---|---|---|
| 对话 MiniCPM5-15B-A2.5B | Q3_gud（官方推荐） | 6.8GB | 0.9GB（32k） | 1.2GB | **8.9GB** |
| 对话 MiniCPM5-15B-A2.5B | Q4_K_M | 9.12GB | 0.9GB（32k） | 1.3GB | **11.3GB** |
| 嵌入 Qwen3-Embedding-4B | Q4_K_M | 2.5GB | 1.2GB（8k） | 0.5GB | **4.2GB** |
| 重排 Qwen3-Reranker-4B | Q4_K_M | 2.5GB | 0.6GB（4k） | 0.5GB | **3.6GB** |
| **合计（Q3_gud）** | | 11.8GB | 2.7GB | 2.2GB | **16.7GB → 24GB 卡 70%** |
| **合计（Q4_K_M）** | | 14.1GB | 2.7GB | 2.3GB | **19.1GB → 24GB 卡 80% / 32GB 卡 60%** |

- **权重 + KV 最低显存**（不含运行时/计算图开销）：按对话 32k 池、嵌入 8k、重排 4k 计，主模型 Q3_gud 为 6.8+0.9+2.5+1.2+2.5+0.6 = **14.5GB**；主模型 Q4_K_M 为 9.12+0.9+2.5+1.2+2.5+0.6 = **16.8GB**。加上运行时开销后分别约 16.7GB / 19.1GB，**显卡最低 24GB**（16GB 卡装不下权重+KV）。
- **按 6 路对话并发落地的总显存（推荐配置）**：对话池提到 48k（6 槽 × 每槽 8k）后，MiniCPM5-15B-A2.5B Q3_gud = 6.8 权重 + 1.4 KV + 1.2 运行时 = 9.4GB；嵌入 4 槽 8k 池 = 2.5+1.2+0.5 = 4.2GB；重排 2 槽 4k 池 = 2.5+0.6+0.5 = 3.6GB；**合计 17.2GB，24GB 卡占 72%、余 6.8GB**。若对话池保持 32k，合计 16.7GB；若主模型换 Q4_K_M，合计 19.6GB（24GB 卡 82% 偏紧，建议 32GB 卡）。
- **6 路并发、每路独占 32k（总池 192k）、三模型均 Q4_K_M 的显存口径**：对话权重 9.12GB + KV 5.25GB（196,608 tokens × 28KB/token）= 14.4GB；嵌入 8k 池（4 槽）2.5+1.2=3.7GB；重排 4k 池（2 槽）2.5+0.6=3.1GB；**权重+KV 合计 21.2GB**；再加运行时开销约 2.3GB → 实际占用约 **23.5GB**，**24GB 卡几乎顶满（98%）不可稳定运行，最低需 32GB 卡（占 73%，余 8.5GB）**。若必须用 24GB 卡：主模型换 Q3_gud 后权重+KV 18.9GB（含开销约 21.1GB，88% 偏紧），或把并发降到 4 路 × 32k。
- KV 极小是该组合的最大优势：上下文池从 32k 提到 48k 只多 0.4GB；但**不要开满 512K**（KV 会涨到约 14.7GB）。
- 24GB 卡配 Q3_gud 余量约 7.3GB（稳定）；配 Q4_K_M 余量约 4.9GB（可跑但偏紧，建议升 32GB 卡）。

**推荐一套配置（提甲方）：**

| 类别 | 配置项 | 规格 |
|---|---|---|
| GPU | 加速卡 | **1 × 24GB**：NVIDIA L4 24GB（72W、7×24 设计）或 RTX 4090 24GB（速度优先）；坚持 Q4_K_M 量化或要更大余量选 RTX 5090 32GB |
| CPU / 内存 | 处理器 / 内存 | 16 核 32 线程 x86_64；64GB DDR5 ECC（最低 32GB） |
| 存储 / 网络 / 电源 | — | 2TB NVMe SSD（生产 RAID1）；1GbE×2；850W 电源（4090）/ 550W（L4）+ 2kVA UPS |
| 软件 | 系统 / 运行时 | Ubuntu 22.04 LTS + NVIDIA Driver 550+/CUDA 12.4+ + llama-server（8081 对话 / 8083 嵌入 / 8084 重排） |
| 对话模型 | MiniCPM5-15B-A2.5B | Q3_gud（官方推荐，6.8GB），**关闭思考模式**（`disable_thinking=true` → 网关传 `enable_thinking=false`） |
| 嵌入 / 重排 | Qwen3-Embedding-4B / Qwen3-Reranker-4B | 均 Q4_K_M；嵌入 2560 维沿用现有索引，免重建 |
| 参考预算 | 整机 | 约 ¥4~6 万（24GB 卡） |

**启动命令：**

```bash
# 对话（8081）：官方建议 -fa on --min-p 0 --jinja；6 槽共享 32k 池
llama-server -m LCO-MiniCPM5-15B-A2_5B-Q3_gud.gguf -a MiniCPM5-15B-A2.5B \
  -ngl 99 -fa on --min-p 0 --jinja -c 32768 -np 6 --cache-prompt \
  --host 0.0.0.0 --port 8081

# 嵌入（8083）与重排（8084）同 3.4 节
llama-server -m Qwen3-Embedding-4B-Q4_K_M.gguf --embeddings --pooling last \
  -ngl 99 -c 8192 -b 2048 -ub 512 -np 4 --host 0.0.0.0 --port 8083
llama-server -m Qwen3-Reranker-4B-Q4_K_M.gguf -ngl 99 -c 4096 -np 2 --host 0.0.0.0 --port 8084
```

应用侧 `.env`：`CHAT_CONCURRENCY=6`、`PIPELINE_CONCURRENCY=8`、`EMBEDDING_CONCURRENCY=4`、`RERANKER_CONCURRENCY=2`、`MODEL_SLOT_AUTODETECT=true`、`EMBEDDING_DIMENSIONS=2560`、`BATCH_REQUEST_BUDGET_SEC=45`、`ENABLE_POST_QUALIFICATION_RERANK=true`；模型配置保持 `disable_thinking=true`。

**性能预期（2.5B 激活，工程估算，以实测为准）**：RTX 4090 24G：单户约 2~4s，50 户约 50~80s（满足 90s）；L4 24G：单户约 5~9s，50 户约 3~4.5 分钟（单户达标、批量偏慢）；RTX 5090 32G：单户 1.5~3s，50 户约 35~60s。

**落地提醒**：① 该模型默认开启思考模式，**务必关闭**，否则输出 token 成倍增加、90s 必超；若模板不识别 `enable_thinking=false`，用 llama-server `--reasoning-budget 0` 兜底。② 2026-12-03 新开源模型，上线前先跑 10 户 A/B 与回归测试，确认 JSON 输出稳定性与网关兼容。③ Q3_gud 为官方推荐量化；对精度敏感可换 Q4_K_M + 32GB 卡。

---

## 四、方案二：纯 CPU 方案（≤10B 对话模型 + 轻量向量模型）

### 4.1 模型选型

| 角色 | 模型 | 量化 / 体积 | 选型理由 |
|---|---|---|---|
| 对话推理 Chat | **Qwen3.5-9B**（9B Dense，10B 以内） | Q4_K_M，约 6.0GB | 10B 以内质量最优档，抽取/研判/归因能力明显强于 4B；纯 CPU 可跑 |
| 对话备选（速度优先） | **Qwen3.5-4B**（当前线上已验证） | Q5_K_M，约 3.1GB | 响应约快 1 倍，适合交互对话；可与 9B 同时常驻（内存充足），按场景切换配置 |
| 嵌入向量 Embedding | **Qwen3-Embedding-0.6B**（596M，1024 维） | Q8_0，约 0.64GB | 同系列中文检索能力保留较好，体积仅 4B 版的 1/4，CPU 单条查询约 0.1~0.3s |
| 重排 Rerank | **关闭**（`ENABLE_POST_QUALIFICATION_RERANK=false`） | — | 走 `HYBRID_RRF_FALLBACK` 兜底；若坚持保留可加 Qwen3-Reranker-0.6B（Q8 约 0.64GB，CPU 每户增加约 0.5~1s） |

> 向量维度从 2560 变为 1024，**必须在「模型与上下文」新建 embedding 配置并执行全量重建索引**（`POST /api/v1/models/embedding/reindex`，约 9,390 条，CPU 一次性约 20~60 分钟）；系统按 `embedding_profile` 版本管理，存储为 JSONB 变长向量，无需改表结构。切换后内存向量矩阵从约 96MB 降到约 38MB（含对象约 0.9GB → 0.35GB）。

### 4.2 内存与算力测算

| 组件 | 权重常驻 | KV / 运行时 | 合计内存 |
|---|---|---|---|
| Qwen3.5-9B Q4_K_M（`-c 32768 -np 2`） | 6.0 GB | 约 2.0 GB | **约 8.0 GB** |
| Qwen3.5-4B Q5_K_M（可选常驻） | 3.1 GB | 约 1.7 GB | 约 4.8 GB |
| Qwen3-Embedding-0.6B Q8（`-c 4096`） | 0.64 GB | 约 1.0 GB | 约 1.6 GB |
| 应用 + PostgreSQL + Redis + 向量快照 | — | — | 约 4~8 GB |

- 模型常驻合计约 **10~14GB**，容量上 32GB 内存就放得下；**真正的瓶颈是内存带宽**：Qwen3.5-9B Q4 每生成 1 个 token 需读取约 6GB 权重，必须靠多通道 DDR5 喂数据。因此 CPU 选型的第一原则是 **满通道 + 双路/多通道内存**，而不是堆核数。
- 预期算力：双路 64 核 + 8 通道 DDR5-4800 下，9B Q4 解码约 12~20 tok/s、预填充约 150~300 tok/s；4B Q5 解码约 25~40 tok/s。

### 4.3 服务器配置表（纯 CPU 方案，提甲方）

| 类别 | 配置项 | 推荐规格 | 说明 |
|---|---|---|---|
| GPU | 加速卡 | **无**（板载 BMC 显示即可） | 不依赖 GPU 采购 |
| CPU | 处理器 | **双路 64 核 128 线程**：2× Intel Xeon Gold 6430（32C/颗，支持 AVX-512）或 2× AMD EPYC 9354（32C/颗） | 最低 32 物理核；必须支持 AVX2/AVX-512，否则量化推理明显变慢 |
| 内存 | 系统内存 | **256GB DDR5 ECC（8×32GB，满 8 通道）**；最低 128GB（8×16GB） | 容量不是瓶颈，**通道数和双 Rank 带宽才是**；单路 4 通道机型不建议 |
| 存储 | 系统盘 / 数据盘 | **2TB NVMe SSD**（生产建议 RAID1） | 模型约 8GB，DB（1024 维向量约 0.1GB）+ 政策原件 + 备份 |
| 网络 | 网卡 | 1GbE × 2 | 局域网访问 |
| 电源 | 电源 / UPS | 800W 冗余电源；2kVA UPS | 无 GPU，整机约 300~450W |
| 机箱 | 形态 | 2U 机架式服务器 | 优先复用甲方现有机房与虚拟化资源 |
| 软件 | 操作系统 | Ubuntu 22.04 / 24.04 LTS（x86_64） | 信创路线（鲲鹏/海光 + 统信/麒麟）需先做 llama.cpp 编译与性能验证，再定型号 |
| 软件 | 模型服务 | llama-server（CPU）2 个实例：8081 对话 / 8083 嵌入 | 重排不启动 |

**参考预算**：双路 64 核 / 256GB DDR5 / 2TB NVMe 整机约 ¥6~12 万（2026 年 DDR5 内存涨幅较大，须按当期询价）；若甲方能复用现有双路服务器并补齐满通道内存，增量投入可显著降低。相比 GPU 方案，省去了 24GB 加速卡（约 ¥2~2.7 万），但 CPU 与内存规格更高，整机总价未必更低——**CPU 方案的核心价值是「不依赖 GPU 资源即可交付」**。

### 4.4 启动参数与必须调整的应用参数

```bash
# 对话（8081）：纯 CPU，物理核数，锁内存防换页
llama-server -m Qwen3.5-9B-Q4_K_M.gguf -ngl 0 -t 32 -c 32768 -np 2 --mlock \
  --host 0.0.0.0 --port 8081
# 备选 4B 可另起 8082 端口常驻，按场景切换模型配置

# 嵌入（8083）：CPU
llama-server -m Qwen3-Embedding-0.6B-Q8_0.gguf --embeddings --pooling last \
  -ngl 0 -t 16 -c 4096 -b 2048 -ub 512 --host 0.0.0.0 --port 8083
```

**`.env` 必须同步调整（否则默认 6~20 秒超时会把所有大模型调用打成超时降级，精准率断崖下跌）：**

| 参数 | GPU 方案 | 纯 CPU 方案 | 说明 |
|---|---|---|---|
| `CHAT_CONCURRENCY` | 6 | **2** | CPU 并发收益有限，避免互相拖慢 |
| `PIPELINE_CONCURRENCY` | 10 | **2** | 在途户数 |
| `EMBEDDING_CONCURRENCY` | 4 | **2** | |
| `RERANKER_CONCURRENCY` | 2 | 1 | 重排已关闭，留空不影响 |
| `ENABLE_POST_QUALIFICATION_RERANK` | true / false | **false** | 关闭重排，走 RRF 兜底 |
| `CHAT_EXTRACT_TIMEOUT_SEC` | 10 | **90** | 默认 10s 在 CPU 上必超时 |
| `CHAT_HARD_CASE_TIMEOUT_SEC` | 14 | **120** | |
| `CHAT_FIT_JUDGE_TIMEOUT_SEC` | 20 | **120** | 保留 LLM 对症研判，不要关 |
| `CHAT_CLAUSE_VERIFY_TIMEOUT_SEC` | 18 | **120** | |
| `CHAT_ATTRIBUTION_TIMEOUT_SEC` | 15 | **120** | |
| `EMBEDDING_TIMEOUT_SEC` | 8 | **20** | |
| `BATCH_REQUEST_BUDGET_SEC` | 45 | **1800** | 50 户批量预算放宽到 30 分钟级 |
| `EMBEDDING_DIMENSIONS` | 2560 | **1024** | 需新建 embedding 配置并重建索引 |
| `MODEL_SLOT_AUTODETECT` | true | true | 自动收敛到服务端槽位数 |

**部署配套调整**：Nginx 反代 `proxy_read_timeout` 调到 1800s 以上（默认 60s 会直接 504）；批量改为前端分片/异步提交（20+20+10 分 3 片，每片约 20~30 分钟）；建议夜间批处理，交互对话切 4B 配置。

### 4.5 性能预期与适用边界

| 指标 | GPU 方案（9B + 24GB 卡） | CPU 方案（9B） | CPU 方案（4B 备选） |
|---|---|---|---|
| 单户耗时 | 约 4~15 秒（4090 约 4~8s，L4 约 8~15s） | 约 60~120 秒 | 约 30~60 秒 |
| 50 户批量 | 约 2~7 分钟（RTX 5090 32G 约 60~100 秒） | 约 1~1.5 小时 | 约 30~50 分钟 |
| 是否满足 8s / 90s 验收线 | 单户基本满足；50 户 90s 偏紧（5090 可接近） | 不满足 | 不满足 |
| 适用场景 | 生产、日常批量、多人并发 | 演示、低频办理、夜间批处理 | 交互对话、轻量批量 |

> 说明：以上为按模型体积、内存带宽与当前提示词长度推算的工程估算，落地后应以 `live_acceptance_eval.py` 实测为准。若 CPU 服务器内存 ≥ 128GB，也可尝试 Qwen3.5-35B-A3B Q4（激活仅 3B，约 25GB 内存，速度约 8~15 tok/s，质量远高于 9B），作为「CPU + 大 MoE」的折中路线单独实测。

### 4.6 选定 CPU 组合配置：Qwen3.5-4B Q4_K_M + Qwen3-Embedding-0.6B Q8 + 关闭重排

**模型与并发**：主推理 Qwen3.5-4B（Q4_K_M，约 2.6GB），嵌入 Qwen3-Embedding-0.6B（Q8_0，0.64GB，1024 维），**舍去重排模型**（走系统内置 `HYBRID_RRF_FALLBACK` 兜底）。对话 **2 路并发**（`-c 32768 -np 2`，共享 32k 池、每路 16k），嵌入 2 路（4k 池）；CPU 推理瓶颈在内存带宽，2 路即可让预填充与解码重叠并打满双路内存通道，超过 2 路收益递减、单请求延迟明显上升。

**内存测算（权重 + KV + 运行时）：**

| 组件 | 量化 | 权重 | KV | 运行时 | 小计 |
|---|---|---|---|---|---|
| 对话 Qwen3.5-4B（2 路，32k 池） | Q4_K_M | 2.6GB | 1.0GB | 0.5GB | **4.1GB** |
| 嵌入 Qwen3-Embedding-0.6B（2 路，4k 池） | Q8_0 | 0.64GB | 0.44GB | 0.3GB | **1.4GB** |
| 重排 | 关闭 | — | — | — | 0 |
| **模型合计** | | 3.24GB | 1.44GB | 0.8GB | **约 5.5~5.7GB** |

**整机配置（提甲方）：**

| 类别 | 配置项 | 规格 |
|---|---|---|
| CPU | 处理器 | **双路 64 核 128 线程**（2× Xeon Gold 6430 或 2× EPYC 9354，支持 AVX-512）；最低 32 物理核 |
| 内存 | 系统内存 | **256GB DDR5 ECC（8×32GB，满 8 通道）**，最低 128GB（8×16GB） |
| GPU / 存储 | — | 无 GPU；2TB NVMe SSD（生产 RAID1） |
| 电源 / 机箱 | — | 800W 冗余电源 + 2kVA UPS；2U 机架式 |
| 软件 | — | Ubuntu 22.04 LTS + llama-server（8081 对话 / 8083 嵌入），不启动重排服务 |

> 内存容量说明：模型常驻仅约 6GB，容量不是瓶颈；配 256GB 是因为 CPU 推理每 token 需读取全部权重，必须靠满 8 通道 DDR5 提供带宽（单路 4 通道机型不建议），同时为 PostgreSQL、向量快照（9,390×1024 维约 0.35GB）、页缓存、备份与日志留余量。

**启动参数与 `.env`：**

```bash
# 对话（8081）：2 路共享 32k 池
llama-server -m Qwen3.5-4B-Q4_K_M.gguf -ngl 0 -t 32 -c 32768 -np 2 --mlock \
  --host 0.0.0.0 --port 8081
# 嵌入（8083）：必须 --pooling last
llama-server -m Qwen3-Embedding-0.6B-Q8_0.gguf --embeddings --pooling last \
  -ngl 0 -t 16 -c 4096 -b 2048 -ub 512 --host 0.0.0.0 --port 8083
```

`CHAT_CONCURRENCY=2`、`PIPELINE_CONCURRENCY=2`、`EMBEDDING_CONCURRENCY=2`、`ENABLE_POST_QUALIFICATION_RERANK=false`、`EMBEDDING_DIMENSIONS=1024`（新建 embedding 配置并全量重建索引）、`CHAT_EXTRACT_TIMEOUT_SEC=90`、`CHAT_HARD_CASE_TIMEOUT_SEC=120`、`CHAT_FIT_JUDGE_TIMEOUT_SEC=120`、`CHAT_CLAUSE_VERIFY_TIMEOUT_SEC=120`、`CHAT_ATTRIBUTION_TIMEOUT_SEC=120`、`EMBEDDING_TIMEOUT_SEC=20`、`BATCH_REQUEST_BUDGET_SEC=1800`；Nginx `proxy_read_timeout` ≥ 1800s，批量按 20+20+10 分片异步提交。

**性能与适用边界**：单户约 25~45 秒，50 户批量（2 路并发）约 20~35 分钟，**达不到「单户 ≤8s、50 户 ≤90s」验收线**，适用于演示、低频办理与夜间批处理。参考预算：整机约 ¥6~12 万（内存价格波动大，按当期询价；复用现有双路服务器可显著降低投入）。

---

## 五、两方案对比与选型建议

| 对比项 | 方案一：GPU 版（推荐：9B + 24GB 卡） | 方案二：纯 CPU 版 |
|---|---|---|
| 对话模型 | Qwen3.5-9B Q4_K_M（可选 ERNIE-4.5-21B-A3B） | Qwen3.5-9B Q4_K_M（备选 4B） |
| 向量模型 | Qwen3-Embedding-4B，2560 维（沿用现有索引） | Qwen3-Embedding-0.6B，1024 维（需重建索引） |
| 重排模型 | Qwen3-Reranker-4B（可关 / 可换 0.6B） | 关闭，RRF 兜底 |
| GPU | **1× 24GB**（RTX 4090 / L4 24G / A10 24G；速度优先 RTX 5090 32G） | 无 |
| CPU | 16 核 32 线程 | 双路 64 核 128 线程 |
| 内存 | 64GB ECC | 256GB DDR5 ECC（满 8 通道，最低 128GB） |
| 存储 | 2TB NVMe | 2TB NVMe |
| 模型占用 | 显存 16.6GB（9B + 4B嵌入 + 4B重排）/ 12.4~13.0GB（关重排或换 0.6B） | 内存约 10~14GB |
| 单户 / 50 户耗时 | 4~15s / 2~7 分钟（RTX 5090 32G 约 60~100s） | 60~120s / 1~1.5h（9B） |
| 精准率预期 | 基准（略低于 35B 档，高于现网 4B；ERNIE-21B-A3B 中文更强，建议 A/B） | 抽取与研判质量下降（主因是模型变小，不是去重排）；排序略有下降 |
| 参考整机预算 | 约 ¥4~6 万 | 约 ¥6~12 万（或复用现有服务器） |
| 适用结论 | 生产环境首选 | 无 GPU 资源时的「可跑通、可演示、可低频生产」方案 |

**给甲方的选型建议（分阶段，应用层零改造）：**

1. **预算允许**：上 **1× 24GB 单卡整机**，对话 9B（或 ERNIE-21B-A3B）+ 嵌入 4B + 重排 4B（合计 16.6GB，69% 占用）；若想再省，先关重排（省 3.6GB 显存与一个服务），对业务影响最小。**必须压进 50 户 ≤90s** 或想保留 ERNIE-21B + 4B 嵌入/重排，再升 RTX 5090 32G。
2. **完全没有 GPU 资源**：先按 **CPU 方案**交付（9B + 0.6B 向量 + 关重排 + 调大超时），明确告知甲方：**可跑通、结果可用，但单户 1~2 分钟、50 户约 1 小时级**，适合演示与低频办理；后续任意一台 24GB 卡到位，只需改 `.env` 里的模型地址与并发/超时参数、重建一次 2560 维索引即可无缝切回 GPU 方案，**业务代码与数据库结构无需改动**。
3. **折中过渡**：CPU 机器上先跑 9B 批量 + 4B 对话双实例；重排保持关闭，若甲方对推荐表顺序敏感，再加 Qwen3-Reranker-0.6B（约 2GB 内存，CPU 可跑）。

---

## 六、附：关键环境变量速查

| 变量 | 作用 | GPU 方案 | CPU 方案 |
|---|---|---|---|
| `CHAT_MODEL_ENDPOINT` / `CHAT_MODEL_NAME` | 对话模型服务 | `http://<host>:8081` / `qwen3.5-9b`（或 `ernie-4.5-21b-a3b`） | `http://<host>:8081` / `qwen3.5-9b` |
| `EMBEDDING_MODEL_ENDPOINT` / `EMBEDDING_MODEL_NAME` | 向量模型服务 | `:8083` / `qwen3-embedding-4b` | `:8083` / `qwen3-embedding-0.6b` |
| `RERANKER_MODEL_ENDPOINT` / `RERANKER_MODEL_NAME` | 重排模型服务 | `:8084` / `qwen3-reranker-4b`（或 0.6b） | 留空 / 关闭 |
| `EMBEDDING_DIMENSIONS` | 向量维度 | 2560 | 1024 |
| `ENABLE_POST_QUALIFICATION_RERANK` | 资格核验后重排开关 | true（不用则 false） | false |
| `CHAT_CONCURRENCY` / `PIPELINE_CONCURRENCY` | 并发 | 6 / 10 | 2 / 2 |
| `BATCH_REQUEST_BUDGET_SEC` | 批量预算（秒） | 45 | 1800 |
| 各 `*_TIMEOUT_SEC` | 模型调用超时 | 默认值 | 90~120 |

---

## 七、风险与说明

1. **显存/耗时数字为工程测算值**：权重体积来自公开 GGUF 量化文件大小，KV 按各模型架构与上下文长度估算，运行时开销按 0.5~1.5GB 预留；实际以 llama.cpp 加载后的显存日志与 `live_acceptance_eval.py` 实测为准。
2. **上下文槽位口径**：llama.cpp `--ctx-size` 为并发槽位共享总池；vLLM 若要求每路独占长上下文，KV 需按并发倍数预留，需升一档显卡（9B 需 32GB、ERNIE-21B 需 48GB）。
3. **价格波动**：2026 年 GPU 与 DDR5 内存价格波动较大，预算表仅作量级参考，采购前需重新询价；GPU 推荐专业卡（带 ECC、7×24 设计），不建议用消费级显卡承载生产。
4. **模型口径**：百度官方开源的 ERNIE 4.5 MoE 为 21B-A3B（21B 总参 / 3B 激活），没有官方 15B 档；任何“15B MoE”说法请先核对官方模型卡。Qwen3.5-9B / ERNIE-21B-A3B 的实际抽取与研判质量需用 50 户样本 A/B 实测确认后再定主力。
4. **信创适配**：如甲方要求国产化（昇腾 910B 64GB + MindIE/vLLM-Ascend、鲲鹏/海光 CPU），模型权重通用，但推理框架与启动参数需重新适配与压测，周期与风险需单列。
5. **切换向量模型**：务必先建新 embedding 配置 → 全量重建索引 → 校验索引覆盖率 100% 且探针查询维度正确后再切换激活，避免在线检索静默失效。
