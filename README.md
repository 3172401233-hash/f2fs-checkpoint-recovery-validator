# f2fs-checkpoint-recovery-validator

面向 F2FS checkpoint 半提交场景的确定性崩溃恢复验证器。它用零第三方依赖的 Python 标准库实现一套可执行的磁盘协议、崩溃注入器、严格恢复仲裁和验收矩阵，覆盖 NAT、SIT、SSA、orphan inode、node/data 与 checkpoint pack 在真实写入顺序中的多个崩溃点。

## 解决的问题

崩溃时可能只有部分元数据或 checkpoint pack 落盘：

- 新 checkpoint 的 payload/header/tail 只写了一半，旧 pack 与新 pack 同时存在；
- NAT、SIT、SSA、node、data 分阶段更新，磁盘上可能混合旧代际和新代际块；
- 直接把最新出现的 header 当作提交，会读到半完成映射，造成文件块丢失或错误映射；
- SIT 计数、SSA 属主和 orphan inode 未回收，导致 segment 计数错误和残留 orphan。

本项目的恢复原则是：**只有 magic、长度、CRC、pack id/version、payload/header 摘要和 commit tail 全部一致的 pack 才是完整提交**；否则回退到最近一个完整可信 checkpoint，并只使用该 checkpoint 指向的代际元数据重建唯一视图。

## 快速开始

要求 Python 3.10+，无需安装依赖。

```bash
# 单元测试 + 63 个崩溃场景（3 个种子 × 21 个崩溃点）+ 吞吐基准
./run_checks.sh

# 仅运行标准库单元测试
python3 -m unittest discover -s tests -v

# 运行完整验收并写入 artifacts/report.json
python3 -m f2fs_recovery.acceptance \
  --seeds 3 \
  --report artifacts/report.json \
  --benchmark-mib 8

# 保留每个崩溃点镜像，便于人工检查
python3 -m f2fs_recovery.acceptance \
  --seeds 1 \
  --report /tmp/f2fs-report.json \
  --workdir /tmp/f2fs-images \
  --benchmark-mib 4

# 恢复单个镜像并输出摘要
python3 -m f2fs_recovery recover /tmp/f2fs-images/seed-01-torn_header.img --summary

# 单独运行配对顺序读写基准
python3 -m f2fs_recovery benchmark --mib 8 --rounds 15
```

`run_checks.sh` 在任一测试、矩阵门禁或 SLO 失败时返回非零退出码。

## 验收门禁

每个 `(seed, crash_point)` 都检查十项：

| 检查项 | 含义 |
| --- | --- |
| `unique_trusted_view` | 只选出一个完整可信 checkpoint 和一个代际视图，不混合新旧状态 |
| `lost_blocks_zero` | 可信版本的每个逻辑块都存在、可读且内容与确定性 oracle 一致 |
| `wrong_mappings_zero` | NAT→node、node extent→data、data header owner/index、物理块归属全部一致 |
| `segment_counts_exact` | orphan 回收后的 SIT 计数与实际 node/data 占用逐 segment 相等 |
| `ssa_consistent` | 每个有效数据块都有匹配 SSA 条目，无不可达 SSA 记录 |
| `orphans_cleaned` | checkpoint 列出的 orphan inode/node/data 全部回收，结果无残留 |
| `slo_recovery_time` | 单次恢复时间不超过 30 秒 |
| `slo_memory_budget` | 恢复工作集峰值不超过 2 MiB |
| `deterministic_recovery` | 同一镜像连续恢复两次得到相同指纹、映射和计数 |
| `expected_version` | 崩溃后选择的版本等于该注入点应提交或应回退的版本 |

聚合 SLO 还检查：

- 最大恢复时间 ≤ `30s`；
- 最大恢复内存 ≤ `2,097,152` 字节；
- 恢复后配对顺序读/写吞吐中位数分别不低于正常基线的 `80%`。

## 崩溃点与提交顺序

注入器按以下顺序构造一次 v2 checkpoint 写入：

```text
no_checkpoint
no_crash
mid_data / after_data
mid_node / after_node
mid_nat / after_nat
mid_sit / after_sit
mid_ssa / after_ssa
mid_orphan / after_orphan
mid_payload / after_payload
mid_header / after_header
mid_tail / after_tail
after_tail
torn_header
```

版本仲裁结果与真实原子提交边界一致：

- `no_crash` 和 `after_tail`：新 pack `pack_id=2, checkpoint_version=2` 完整，恢复到 v2，`valid_packs=[2, 1]`。
- `after_tail` 之前的所有元数据阶段：v2 表块可能已部分写入，但 v2 CP pack 尚未完整提交；两个旧 pack `[0, 1]` 仍有效，恢复到 v1。
- 开始覆盖 slot 0 的新 CP pack 后（`mid_payload` 到 `after_header`、`mid_tail`、`torn_header`）：旧 slot 0 被破坏，slot 1 的旧 pack 仍完整，因此 `valid_packs=[1]` 并回退 v1。
- `torn_header` 模拟 header CRC/正文损坏；恢复器拒绝该 pack，不会把撕裂 header 当成提交。

`mid_*` 会留下只写一部分的块或记录；`after_*` 表示当前阶段已完整落盘但下一阶段/提交尾尚未完成。

## 磁盘协议

块大小固定为 4096 字节。所有元数据块使用 24 字节头：

```text
magic[8] | version u64 | crc32(body) u32 | body_length u32 | JSON body
```

主要 magic：

| Magic | 块 | 内容 |
| --- | --- | --- |
| `F2FSB_SB` | block 0/1 双超级块副本 | 格式、块大小、布局几何 |
| `F2FSCPHD` | checkpoint header | pack id、版本、payload CRC、tail 位置 |
| `F2FSCPPL` | checkpoint payload | NAT/SIT/SSA/orphan 块指针、文件映射、orphan 列表、状态摘要 |
| `F2FSCPTL` | checkpoint tail | commit 标记、header/payload SHA-256 |
| `F2FSNATB` | NAT | inode → node block |
| `F2FSSITB` | SIT | 每个 segment 的有效块计数 |
| `F2FSSSAB` | SSA | 数据 extent → owner inode |
| `F2FSORPH` | orphan list | 待回收 inode |
| `F2FSNODE` | node block | JSON inode 元数据与 extent |
| `F2FSDATA` | data block | 32 字节头 + 4064 字节确定性负载和 CRC |

默认布局保留独立的旧/新代际表块和高水位数据/node 分配区，因此崩溃后的镜像同时包含旧可信代际和未提交新代际；恢复器只通过可信 CP 指针访问其中一套。

## 恢复算法

1. 流式读取两个 CP slot 的 header、payload、tail，逐块校验 magic、长度、CRC 和摘要。
2. 扫描全部 pack，按 `(checkpoint_version, pack_id)` 选择最新完整 pack；没有任何完整 pack 时抛出 `NoTrustedCheckpointError`，绝不猜测半提交状态。
3. 读取该 CP 指向的 NAT、SIT、SSA、orphan 块，并校验元数据代际版本。
4. 经 NAT 读取 node，展开 extent，逐块校验 data header、CRC、owner 和逻辑偏移。
5. 回收 CP orphan 列表中的 inode/node/data，释放对应 block，并把 SIT 计数减去 orphan 占用。
6. 用实际活跃 node/data 映射重算 segment 计数，与修复后的 SIT 比较。
7. 展开 SSA extent，核对每个活跃数据块的属主，并排除属于 orphan 的 SSA 记录。
8. 对规范化视图计算 SHA-256 指纹；重复恢复必须得到相同结果。

## 代码结构

```text
f2fs_recovery/
  budget.py        # 固定 2 MiB 恢复工作集预算
  errors.py        # 稳定错误类型
  layout.py        # 块编码、CRC、文件随机访问、镜像缓冲
  scenario.py      # 确定性 workload、21 个崩溃点、写入顺序注入
  recovery.py      # CP 仲裁、代际隔离、对账、orphan 回收
  benchmark.py     # 配对交错顺序读写基准
  acceptance.py    # 63 场景矩阵、十项门禁、JSON 报告和 CLI
  cli.py           # matrix/recover/benchmark 命令
tests/
  test_layout.py
  test_recovery_matrix.py
  test_acceptance_report.py
run_checks.sh
pyproject.toml
```

## 最近一次验收结果

运行 `./run_checks.sh` 后，`artifacts/report.json` 记录完整结果。本次实测（Python 3.14、8 MiB 配对基准、15 轮交错采样）为：

- `63/63` 个 `(seed, crash_point)` 场景通过，十项检查全部为 true；
- 最大恢复时间 `0.011687s`，远低于 `30s` 上限；
- 恢复工作集峰值 `6501` 字节，低于 `2,097,152` 字节固定预算；
- 基线顺序写/读中位数为 `2482.0 / 3679.1 MiB/s`，恢复后为 `2555.0 / 3510.6 MiB/s`；
- 写/读吞吐比率分别为 `0.9664` 和 `0.9058`，均高于 `0.80` 门禁；
- 两次恢复指纹一致，`lost_blocks`、`wrong_mappings`、`ssa_errors`、`orphan_leaks` 均为空。

该项目是可执行的 F2FS 崩溃恢复语义验证器，不直接挂载真实 Linux F2FS 内核文件系统；磁盘协议和提交边界按 F2FS checkpoint/NAT/SIT/SSA/orphan 的关键不变量建模。接入真实内核镜像时，可将 `layout.py` 的块编码替换为实际 F2FS 结构，并保留 `recovery.py` 的“完整 pack 仲裁 + 代际指针 + 全量对账”流程。
