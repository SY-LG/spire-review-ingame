# 构建 Windows 安装包

准备 Windows x64、《杀戮尖塔 2》v0.115.0、官方 SpireAdvisor 1.9.0、Git、Python 3.11 或更新版本、.NET 9 SDK，以及单独解压的 **Windows x64 .NET 9 Runtime**。本版安装包使用 Runtime 9.0.23。

以下命令在仓库根目录的 PowerShell 中执行。将 `$game` 和 `$runtime` 指向实际位置。

```powershell
$ErrorActionPreference = 'Stop'
$game = 'C:\Games\Steam\steamapps\common\Slay the Spire 2'
$runtime = 'C:\Tools\dotnet-runtime-9.0.23-win-x64'
$upstream = Join-Path $PWD 'build/spirenet'

dotnet build .\SpireReviewInGame.csproj -c Release "-p:GameDir=$game"

git clone --depth 1 --branch v2.2 https://github.com/YuuLuo/spirenet.git $upstream
$commit = git -C $upstream rev-parse HEAD
if ($commit -ne '192d5c650e8156481db515c67fc5fa182e6c7a13') {
    throw "Unexpected SpireNet revision $commit"
}
git -C $upstream apply (Join-Path $PWD 'third_party/spirenet-room-replay.patch')
git -C $upstream apply (Join-Path $PWD 'third_party/advisor-1.9.0-game-0.115.patch')
Copy-Item .\source\RelicEvidence.cs (Join-Path $upstream 'host/SpireHost.Search/')
Copy-Item .\source\RoomCheckpointReplay.cs (Join-Path $upstream 'host/SpireHost.Search/')
Copy-Item .\source\CombatCheckpointReplay.cs (Join-Path $upstream 'host/SpireHost.Search/')
python (Join-Path $upstream 'host/tools/prepare_game_dir.py') $game
& (Join-Path $upstream 'host/make-publicized.ps1')
dotnet build (Join-Path $upstream 'host/SpireHost/SpireHost.csproj') -c Release -p:DebugType=None -m:1 -nodeReuse:false -p:UseSharedCompilation=false

python .\tools\package_windows.py `
    --mod-dll .\bin\Release\net9.0\SpireReviewInGame.dll `
    --spirenet-root $upstream `
    --dotnet-runtime $runtime
```

构建成功后，安装包位于 `dist/SpireReview-InGame-v0.15.0-dev.zip`，同目录生成对应的 `.zip.sha256` 校验文件。构建依赖的游戏文件和词表留在本机，安装时从已有的游戏和 Advisor 准备。

打包脚本会校验并收录 `SpireReviewInGame/legacy_0143`。此目录固定为 0.14.3-dev 提交 `013d6f187afd6af6efe48ac748b86eec388f5a99` 的 `SpireReviewInGame/bridge/*.py`，统一行尾并去除文件末尾多余的空行。两代分析器共用一份重放引擎。构建和运行时均无需检出旧分支。

### 安装自检工具

在 Windows 10/11 x64 构建时，确保 PATH 中的 `dotnet --list-sdks` 能找到 SDK 9。打包脚本用 SDK 的 Roslyn 和 Windows 自带的 .NET Framework 4.8 / WPF 编译 `tools/doctor`，无需额外的 NuGet 包。安装器与工具共享 `compatibility.json` 中的兼容要求。打包时把本包关键文件的 SHA-256 校验值嵌入工具，版本不匹配时会保留静态检查并跳过对应的动态调用。更换 Advisor 时还要核对 `probe.py` 中官方推理代码的摘要。构建原版上游时使用可信的源码和运行库。

`tools/package_windows.py` 会在 ZIP 旁生成同版的 `尖塔复盘自检.exe`。ZIP 内安装脚本旁有相同文件，安装时复制为 `SpireReviewDoctor.exe` 供游戏内调用。独立分发时直接提供外部的单文件即可。使用 `--output-dir` 可指定其他输出目录。添加 `--test-doctor` 会先运行隔离的目录、设置、报告脱敏、WPF 布局和图片编码测试，生成两张模拟故障示例图。示例图不进入安装包。

自动核查可用 `尖塔复盘自检.exe --export 输出目录`，生成同名 PNG 和 UTF-8 TXT。进程退出码 0 表示报告已生成，具体检查结果见文件。自检不需要网络或管理员权限。测试中不要将个人日志、模型、游戏或配置文件加入仓库。

### 正式发布

打包脚本从 `SpireReviewInGame/SpireReviewInGame.json` 读取版本号。`SpireReviewInGame.csproj` 的 `<Version>`、README、本文的安装包名和 `CHANGELOG.md` 应与清单一致。`dev` 分支的版本号保留 `-dev` 后缀。

发布正式版时，在 `main` 上给构建并验证过的提交打 `vX.Y.Z` 标签。以 `main` 为目标创建 GitHub Release，上传同一版的 `SpireReview-InGame-vX.Y.Z.zip`、对应的 `.zip.sha256` 和根目录的 `install.ps1`，再正式发布。将给玩家看的更新说明写在「一键更新」小节之前。

发布、编辑或撤回 Release 后，GitHub Actions 的 `Update release manifest` 会复用游戏的校验逻辑，把符合条件的最高正式版写入 `main` 的 `update.json`。工作流需要对 `main` 的写入权限。补传附件或使用 `GITHUB_TOKEN` 创建 Release 后，手动运行该工作流并确认成功。客户端优先读取该文件，读取失败时再查 API。

游戏内只提示发布完成、标签提交已进入 `main` 的正式版。复制的命令按标签获取安装脚本并传入 `-Tag vX.Y.Z`。保留脚本的这个参数，确保玩家安装的是提示里的版本。原有不带参数的一键安装命令仍查询最新 Release，并核对分支、校验文件和包内版本。

适配补丁以 SpireAdvisor v1.9.0 的 `mod/HostSrc` 为观测编码来源，同时更新游戏文件校验、角色统计接口、洗牌记录和官方英文描述基准。官方 Advisor 安装及模型不做修改。安装器复制并校验其 `vocab.json`、`catalog.json`、`fair-localization-eng.json`；未知字段使用官方原版的 UNK 编码，继续推理并展示模型返回值，不添加额外界面标注。
