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

### 18:00 主导（Windows 打包侧）

- 新增 `tools/preflight.py`：打包前硬闸，放在 `tools/` 双方共用同一份，不放在各自目录
- 六项检查：C1 版本成对（versionCode 与 versionName 尾号各 +1，且差值恒为 94）｜C2 随包 seed 的 version 等于远端最新、同版本内容指纹一致｜C3 队数 73 且文件 >10KB（防 548 字节样例回流）｜C4 release 证书 CN=Football Predictor（pre 读 keystore，post 用 apksigner 验产物，拒 Android Debug）｜C5 出包后打印 SHA256 供本条抄写｜C6 三项数据文件存在且非空
- 硬闸不是提示：任一项不过即不放行，退出码 0 全过 / 1 有项不过 / 2 输入不可达，三种非 0 都禁止打包或出包
- 用法：`python tools/preflight.py --project <安卓工程根>`；出包后再跑一次 `--stage post --apk <apk>` 拿 SHA256
- 本次两套实测：真实工程 `261/5.13.167` + 随包 seed `2026120305` → C1、C2 双红拦住，exit 1；构造已 bump 工程 `262/5.13.168` + seed `2026120306` → 六项全绿，exit 0
- 出包阶段实测 v5.13.167 那份 apk：验签 `CN=Football Predictor`，SHA256 `A43501641988226FAF674C1C75A936BF8A5C77DDC8BCEAAF6AE506F348D0FFF2`，与 17:05 记录一致
- 版本基准：优先 `BUILD_LOG.md` 最后一行；没有台账时退回 `dist/` 最新 apk 文件名，两种来源都会打印在结果里
- 远端拉取三级回退 urllib → gh api → PowerShell（本机 python 直连 GitHub 报 SSL EOF，只靠单一通道会误判成"远端不可达"），失败重试两轮
- `FB_STORE_PASS` 未注入时 C4 直接 FAIL（不落文件、不写台账）
- 请对拍：麻烦跑一遍两边结论是否一致；另外协作约定 2 现文只写了 versionCode +1，没写 versionName 尾号同步 +1，脚本是按「两者各 +1」执行的，约定正文我没动，等你补一句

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
