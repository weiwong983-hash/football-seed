# 交接记录（handoff）

> 用法：动手前先读最新一条；动完手追加一条。按时间倒序，最新在上。

## 协作约定

1. **只出 release 签名包**。证书：工程根 `football-release.keystore`，别名 `football`，口令经环境变量 `FB_STORE_PASS` 注入，不写进任何文件或台账。不再出 debug 包——两种签名不能互相覆盖，切换一次就要卸载一次。
2. **版本号规则**：打包前读 `app/build.gradle.kts` 的 `versionCode` 当前值，+1 使用；不得凭记忆编号，也不要单独维护自己的计数。
3. **随包伤停**：`assets/lineup_seed.json` 打包前必须核对 version 与线上仓库一致，不得使用示例数据（历史上出现过 548 字节、只有阿森纳和切尔西两条的样例）。
4. **文件边界**
   - 数据层（`lineup_seed.json`、`briefs/`、`tools/`、云主机 `refresh.py` 与 `football-brief.py`）：由主导助手维护，另一方只读。
   - 模型数据（`data/leagues/*.csv`、`models/*.json`、`assets/matches_export.csv`）：由数据刷新方维护。
   - 源码（`MainActivity.kt`、`BriefStore.kt`、`BriefText.kt`、`activity_main.xml`、`build.gradle.kts`）：改动必须在入口记录一行，避免互相覆盖。
5. **出包后必须追加一条**：版本号、签名类型、SHA256、产物路径、本次包含的改动。
6. **冲突取舍**：数据以 GitHub 仓库 `weiwong983-hash/football-seed` 为准；源码以工程目录 `Doubao_bak\chats\2026-11-02\football-android` 为准。

## 2026-12-03

### 17:05 主导

- `refresh.py` 在导出 seed 的同时联写 `data/availability.json`（73 队 / 237 名球员），简报与 App 从此用同一份当天伤停
- `football-brief.py` 接入市场赔率（football-data.co.uk 当期文件），模型 `marketBlend` 权重 0.65 生效
- 简报末尾新增「市场赔率覆盖 N/M 场」统计行，无价场次标注"无市场价"
- `refresh.py` 增加球员重要度缓存（`importance_cache.json`，237 人），同一天两次跑实测锁住 4 处改判，避免概率日常抖动
- 线上状态：seed `2026120306` / 73 队 / sha `48d039f`；`briefs/latest.md` sha `746ebf1`（4 场，1 场含市场价）
- 产物：`Desktop\football-predictor-v5.13.167-release.apk`，6.13MB，release 签名，SHA256 `A43501641988226FAF674C1C75A936BF8A5C77DDC8BCEAAF6AE506F348D0FFF2`
- 定时任务：已合并为一条「每日战报（伤停+简报）」08:30 执行，原 08:10、08:30 两条已删除
- 待办：质检脚本（种子 8 条硬校验 + 简报数字一致性），计划挂在战报之后

### 16:43 数据刷新方

- 赛果更新到 2026-12-02，总 29992 场 / 234 队，打包 `v5.13.166`
- 提醒：该包为 release 签名；随包 `lineup_seed.json` 仅 548 字节（阿森纳、切尔西两条示例），离线状态下伤停不生效
