# 尖塔复盘 · Spire Review In-Game

**按自己的思路打完一局，再用 AI 复盘。** 尖塔复盘是《杀戮尖塔 2》的游戏内 Mod，让你保留自己探索、判断和做决定的乐趣，同时在打完后学习 AI 怎么处理同样的局面。

**开发测试版 `v0.14.2-dev`** · Windows x64 · 游戏 `v0.115.0` · SpireAdvisor `1.9.0`

这里是 `dev` 分支。测试本版请按[构建说明](BUILDING.md)从源码生成安装包。日常使用推荐[最新正式版](https://github.com/hjhxe/spire-review-ingame/releases/latest)。[查看更新记录](CHANGELOG.md)

## 为什么做这个 Mod

- **开着实时建议，容易被 AI 带着走。** 一看到推荐牌或推荐路线，自己的思路就容易被打断。很多时候，还没想清楚自己为什么要这么打，就已经照着建议选了。
- **靠自己打完一局，光凭回忆又很难找出问题。** 你可能记得最后死在哪一战，却很难判断真正拉开差距的是那场战斗，还是前面的某次选卡、选路或购物。
- **尖塔复盘把学习放到打完以后。** 对局中可以关掉 AI 建议，让工具在后台记录。结束后，再从自己做过的决定里挑出值得回看的几个，比较实选和其他选项。这样既能完整体验自己打牌的过程，也能把复盘学到的东西带到下一局。

## 支持的功能

- **查看整局胜率曲线。** 看预计通关率如何随对局推进而变化。
- **查看每次选择和战斗的胜率变化。** 逐个查看选牌、火堆、事件等选择，以及每场战斗前后的预计通关率。
- **查看局外恶手排行。** 按选择损失排序，找出选牌、选路、购物或事件中最值得回看的几次决定。
- **比较备选选项。** 看换一张牌、走另一条路、选另一个先古遗物或事件选项，预计通关率比实选高或低多少。模拟中确认死亡的一次按 0% 计算，全部模拟都死亡的选项标明「死亡」。
- **从整局曲线进入战斗。** 在「整局复盘」选中一场战斗，点击「查看本场战斗」。侧边总览可按楼层、胜率变化、与 AI 的战后血量差或实际掉血排序。
- **逐手回看战斗。** 用左右方向键切换操作，对照出手前的局面、实选和 AI 推荐。切到「回合对比」查看分歧，或在「AI 重打」选择接管回合。
- **回到关键选择重新尝试。** 从已录制的房间或战斗节点进入练习分支，换一种走法或出牌顺序。练习进度与正式对局分开。
- **边分析，边查看其他对局。** 分析过程中可以点击另一局查看已保存的结果；需要改算另一局时，点击「改为分析这局」。

## 安装开发测试版

### 让 AI 帮你安装

可以把下面一段复制给能操作电脑的 AI 助手。

```text
请在我的 Windows 电脑上安装尖塔复盘 v0.14.2-dev 开发测试版。先确认游戏 v0.115.0、官方 SpireAdvisor 1.9.0、SpireNet v2.2 模型和 Python 环境符合下方要求。优先使用本机的 SpireReview-InGame-v0.14.2-dev.zip，核对包内 Mod 清单的版本号。没有安装包时，按本版 BUILDING.md 从对应源码构建。完全退出游戏后解压，运行 Install-InGame-Review.cmd。最后从 Steam 启动游戏，在主菜单按 F4 验证能否打开复盘。
```

### 手动安装

1. 安装 [SpireAdvisor 1.9.0](https://github.com/YuuLuo/spire-advisor/releases/tag/v1.9.0)，将 `SpireAdvisor` 文件夹放入游戏的 `mods` 目录。在游戏设置里启用 Mod 和 SpireAdvisor。
2. 下载 [SpireNet v2.2 模型](https://github.com/YuuLuo/spirenet/releases/tag/v2.2)，将解压出的 `.pt` 文件放入 `%LOCALAPPDATA%\SpireAdvisor\models`。可以在 SpireAdvisor 的界面点击「打开模型目录」。
3. 安装 Python 3.11 或更新版本，在同一环境中安装 `numpy` 和 `torch`。电脑上有多个 Python 时，可以用环境变量 `SPIRE_REVIEW_PYTHON` 指定要使用的 `python.exe`。
4. 按[构建说明](BUILDING.md)生成 `SpireReview-InGame-v0.14.2-dev.zip`。完全退出游戏，解压后双击 `Install-InGame-Review.cmd`。安装器会从 Steam 查找游戏，也可以用环境变量 `SPIRE_REVIEW_GAME` 指定游戏目录。

更新开发版时请用新源码重新构建并安装。[一键更新](https://github.com/hjhxe/spire-review-ingame/blob/main/README.md#安装与更新)会安装最新正式版。

## 使用方法

### 打开复盘

从 Steam 启动游戏。打完一局后，在主菜单按 **F4** 或点击「尖塔复盘」，单击左侧的一局即可打开。已有结果会直接显示；没有结果且后台空闲时，会开始分析。需要重算当前查看的对局时，点击「重新分析」。

分析时可以继续点击其他对局。已有结果的对局可以直接查看；没有结果的对局会显示提示，同时保留原任务的分析进度。点击「改为分析这局」后，程序会先停止原任务，再开始所选对局。切回正在分析的对局，可以看到最新结果。同一时间只分析一局，各局结果分别显示。

### 战斗复盘

在「复算设置」里开启「录制战斗动作」，记录出牌、药水和选牌操作。打开「战斗复盘」后，可以从总览选择场次，点击「收起总览」为详情留出更多空间。

- **逐手回看**会标出实战时保存的 AI 结果和按操作重放后补算的步骤。推荐权重表示 AI 对各项操作的偏好。
- **回合对比**让 AI 从每个回合的实战开局独立打一回合，方便定位从哪一回合开始出现分歧。
- **AI 重打**让 AI 从所选回合继续战斗。在「复算设置」开启「打开复盘时自动 AI 重打」后，会逐场从第一回合开始模拟，可随时暂停或继续。

### 回档重打

在复盘里选中可练习的节点，点击对应的重打按钮。可以从房间、回合初或指定操作前接手。SpireAdvisor 会先核对决策历史，核对通过后提供实时建议。练习时可以在顶栏点击「重新练习」或「退出练习」。

## 本地数据

分析使用本地 SpireAdvisor。房间存档副本保存在 `%LOCALAPPDATA%\SpireReview\checkpoints`，复盘结果保存在 `%LOCALAPPDATA%\SpireReview\reports`。金币、遗物、药水和卡牌奖励的领取记录保存在 `%LOCALAPPDATA%\SpireReview\reward-actions.jsonl`，供复盘识别实际操作。升级时，旧 Mod 和配置会备份到游戏目录下的 `SpireReviewBackups`。

实战 AI 结果按场次保存在 `%LOCALAPPDATA%\SpireReview\decision-results`。复盘核对局面、操作列表和模型权重后复用相符的结果。连续操作共用一张画面时，复盘会结合进房存档与 `combat-actions.jsonl` 重放并核对中间步骤。

练习存档保存在 `%LOCALAPPDATA%\SpireReview\practice`，与正式存档和战绩分开。

## 源码和更新

- `source/` 包含游戏内界面、录制和 SpireHost 扩展。
- `SpireReviewInGame/bridge/` 包含分析、备选估值和复盘保存逻辑。
- `tools/package_windows.py` 用于生成 Windows 安装 ZIP。
- [设计准则](DESIGN.md) 说明取舍：录制数据只是测试样本，能力优先做成通用机制。

开发测试版在 `dev` 分支维护，正式版在 `main` 分支发布。包内版本号从 Mod 清单读取。[构建说明](BUILDING.md) · [更新记录](CHANGELOG.md)

项目采用 MIT 许可证。离线房间模拟基于 SpireNet v2.2，随包的 SpireHost 更新了观测编码，以匹配 SpireAdvisor 1.9.0。相关 MIT 许可随源码和安装包分发。[项目许可证](LICENSE) · [SpireNet 许可证](third_party/SpireNet-LICENSE.txt) · [SpireAdvisor 许可证](third_party/SpireAdvisor-LICENSE.txt)
