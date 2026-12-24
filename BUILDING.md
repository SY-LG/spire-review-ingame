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

构建成功后，安装包位于 `dist/SpireReview-InGame-v0.14.4-dev.zip`。构建依赖的游戏文件和词表留在本机，安装时从已有的游戏和 Advisor 准备。

打包脚本从 `SpireReviewInGame/SpireReviewInGame.json` 读取版本号。`SpireReviewInGame.csproj` 的 `<Version>`、README、本文的安装包名和 `CHANGELOG.md` 应与清单一致。`dev` 分支的版本号保留 `-dev` 后缀。

发布正式版时，把根目录的 `install.ps1` 作为 Release 资产上传（一键安装命令固定指向 `releases/latest/download/install.ps1`）。验证 ZIP 后，将同一提交打上对应的 `v版本号` 标签，再把 ZIP 上传到这个标签的 GitHub Release。

适配补丁以 SpireAdvisor v1.9.0 的 `mod/HostSrc` 为观测编码来源，同时更新游戏文件校验、角色统计接口、洗牌记录和官方英文描述基准。官方 Advisor 安装及模型不做修改。安装器复制并校验其 `vocab.json`、`catalog.json`、`fair-localization-eng.json`；未知字段使用官方原版的 UNK 编码，继续推理并展示模型返回值，不添加额外界面标注。
