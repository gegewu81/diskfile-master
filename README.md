# diskfile-master

> 老硬盘重生计划 —— 多盘文件整理与磁盘再利用工具

## 这是什么？

家里抽屉里躺着一堆旧硬盘？不知道里面有什么？想利用起来做NAS但无从下手？

diskfile-master 帮你解决「**多块旧硬盘从盘点到再利用**」的完整流程：

```
扫描盘点 → 跨盘分析 → 去重归档 → 盘分配规划
```

## 为什么需要它？

现有工具都是单点工具：
- **Czkawka/fclones**：只能去重，不告诉你盘里有什么、数据怎么分布
- **ncdu/dust**：只能看大小，不做内容分析和跨盘比较
- **diskover**：太重，依赖Elasticsearch，面向企业不是个人
- **FreeFileSync**：只同步，不分析不规划

**没有任何工具提供端到端的多盘管理工作流。** diskfile-master 填补这个空白。

## 核心功能

### 1. 盘点扫描 (Scanner)
插上盘自动扫描，生成结构化报告：
- 文件分类统计（照片/视频/文档/代码...）
- 年份分布（数据时间线）
- 大文件 TOP-N
- 硬盘健康检测（SMART）

### 2. 跨盘分析 (Analyzer)
多块盘扫完后：
- 跨盘重复文件检测（内容级hash）
- 数据重叠/唯一性分析
- 数据价值评估（不可再生 vs 可重建）

### 3. 归档整理 (Organizer)
- 自动生成归档方案
- 分类规则可自定义
- 安全机制：只复制不删除，用户确认后才清理

### 4. 盘规划 (Planner)
- 根据盘规格推荐用途（NAS/冷备份/移动盘...）
- 树莓派NAS配置建议

## 快速开始

```bash
# 安装
pip install diskfile-master

# 扫描一块盘
diskfile scan /mnt/usb1

# 扫描完多块盘后看总览
diskfile overview

# 跨盘去重分析
diskfile dedup --all

# 生成归档方案
diskfile plan --target /mnt/usb1 --strategy consolidate

# 盘用途规划
diskfile repurpose
```

## 典型使用场景

**场景：8块旧硬盘 + 树莓派4B**

| 盘 | 规格 | 扫描结果 | 推荐用途 |
|---|---|---|---|
| 盘1 | 240GB 2.5" | 工作+照片，180GB | NAS系统盘 |
| 盘8 | 500GB 3.5" | 影视为主，350GB | NAS主存储 |
| 盘2-7 | 45-160GB 2.5" | 重复数据多 | 冷备份介质 |

## 技术栈

- Python 3.10+（树莓派友好）
- SQLite（零依赖持久存储）
- xxhash / blake3（高速文件指纹）
- Click/Typer（CLI）
- FastAPI（可选Web UI）

## 项目结构

```
diskfile-master/
├── docs/
│   └── PRD.md              # 产品需求文档
├── src/
│   ├── scanner/             # 盘点扫描模块
│   ├── analyzer/            # 跨盘分析模块
│   ├── organizer/           # 归档整理模块
│   ├── planner/             # 盘规划模块
│   └── web/                 # Web UI（可选）
├── scripts/
│   └── disk_scanner.py      # 早期扫描脚本（已有）
├── tests/
├── config/
└── README.md
```

## 竞品对比

| 能力 | diskfile-master | Czkawka | fclones | diskover | ncdu |
|------|:-:|:-:|:-:|:-:|:-:|
| 多盘扫描报告 | ✅ | ❌ | ❌ | ✅ | ❌ |
| 文件分类统计 | ✅ | ❌ | ❌ | 部分 | ❌ |
| 跨盘去重 | ✅ | ✅ | ✅ | ❌ | ❌ |
| 相似图片 | 规划中 | ✅ | ❌ | ❌ | ❌ |
| 归档方案生成 | ✅ | ❌ | ❌ | ❌ | ❌ |
| 盘用途规划 | ✅ | ❌ | ❌ | ❌ | ❌ |
| 树莓派可运行 | ✅ | ✅ | ✅ | ❌ | ✅ |
| 轻量（<100MB） | ✅ | ✅ | ✅ | ❌ | ✅ |

## 开发路线

- [x] Phase 0: 项目规划 & PRD
- [ ] Phase 1: Scanner（扫描+报告+SQLite存储）
- [ ] Phase 2: Analyzer（跨盘去重+数据分析）
- [ ] Phase 3: Organizer（归档方案+执行）
- [ ] Phase 4: Planner（盘规划+配置建议）
- [ ] Phase 5: Web UI（可选）

## License

MIT

## 致谢

灵感来自：
- [Czkawka](https://github.com/qarmin/czkawka) - 优秀的去重工具
- [fclones](https://github.com/pkolaczk/fclones) - 极速文件去重
- [diskover](https://github.com/diskover/diskover) - 企业级磁盘分析
- [ncdu](https://dev.yorhel.nl/ncdu) - 经典磁盘用量分析
