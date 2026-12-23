# Paper-Bridge

**0.1.0-rc.2 · Windows x64 · 中文界面**

PaperBridge 按 DOI 查找并核对论文正文，单独保存补充材料和源数据。PaperBridge Link 在两台获准使用的电脑之间传递任务和结果。两者都可以独立运行。

| 要做的事 | 使用入口 | 说明 |
| --- | --- | --- |
| 在当前电脑获取、导入论文，或离线筛查表格 | `desktop.py` | [本地版指南](START_HERE.txt) |
| 从另一台电脑提交 DOI，查看校内处理和回传进度 | 两端都运行 `link_desktop.py` | [双机配对、补发与故障排查](LINK_GUIDE.txt) |
| 用脚本读取进度、文件清单和校验值 | 配对后运行 `link_cli.py status` | 返回 JSON，可能包含题名和本地路径 |

## 安装与更新

从 [GitHub Releases](https://github.com/LoidInfinity/Paper-Bridge/releases) 下载对应的 Windows x64 便携包和同名 `.zip.sha256`。用 PowerShell 的 `Get-FileHash -Algorithm SHA256` 核对下载文件。将两个包分别完整解压到本人可写的独立目录，保留 `release.json` 和其余随包文件。

**从 0.1.0-rc.1 或更早版本升级**需要手动换包一次。先停止旧程序，保留旧目录和文献库，分别解压新版。启动本地版后选择原有文献库。双机用户请在两台电脑上分别更新 Link，沿用原 Windows 用户和配对设置。

从 0.1.0-rc.2 开始，两个程序右上角都有“检查更新”。采用 [Reconnect 的发布方式](https://github.com/LoidInfinity/Reconnect)，每个程序独立检查并更新自己的便携包。

| 选项 | 行为 |
| --- | --- |
| 自动检查更新 | 默认开启，启动后及运行期间检查，自动请求至少间隔 12 小时。关闭后仍可手动检查。 |
| 稳定版 / 公测版 / 内测版 | 稳定版只收正式版，公测版另收 beta 和 rc，内测版接收所有预发行版。当前 rc 默认公测版。 |
| 跳过此版本 | 停止自动提示本次版本。手动检查仍可找回。 |
| 下载并更新 | 确认后下载、校验并原地更新。需要先结束正在运行的任务或停止文献桥，重启后手动启动通道。 |

- 更新器从官方 GitHub Releases 读取版本、ZIP 和校验文件，核对下载大小、SHA-256、产品、版本及包内清单。校验值来自同一发布渠道，不能替代独立的软件签名。
- 更新只替换便携包中的程序文件。若发现将被覆盖的文件有本地修改，安装会停止。文件替换或新版离线自检失败时尝试还原原文件，回退不完整时保留备份并提示。意外断电等情况请先保留原目录再手动解压恢复。
- 两个程序的偏好和日志分别位于 `%LOCALAPPDATA%\PaperBridgeUpdates\PaperBridge` 和 `%LOCALAPPDATA%\PaperBridgeUpdates\PaperBridge-Link`。检查时不会上传文献、配对码或 Cookie。源码模式只检查和查看版本，请通过 Git 手动更新。
- 文献桥不会向另一台电脑推送可执行文件。两台电脑各自从 GitHub 下载，只有本机用户确认后才会安装。

## 怎样读懂一次回传

1. 发起端提交 DOI 或指定附件。校内端接收任务后，按本机设置核对正文、收集附件。正文与附件分别记录，正文需要订阅时仍可取得公开附件。
2. 任务详情展示可识别的来源、是否使用存档、是否实际查询开放版本，以及网站验证、预览、页数不足或 DOI 不一致等核对提示。来源为出版商网站本身无法证明订阅生效。
3. 顶部显示直连或中继，以及本机整个通道待同步的字节数。任务列表按已到齐的文件计数。可以按 DOI、题名或任务编号搜索，筛选“进行中”“需处理”“已取得”。
4. 发起端检查清单、文件长度与 SHA-256，全部通过并写入本地后发送签收。签收发送失败时单独重试，不重复向出版商请求论文。

| 界面状态 | 如何理解 |
| --- | --- |
| 待对方签收 | 校内端已发出回执，尚未收到确认。 |
| 本机已收 | 发起端已验收本次结果。若是“仅清单”，文件仍留在校内。 |
| 对方已签收 | 校内端已收到针对本次回执的确认。请另看正文和附件的获取结果。 |
| 待检查 | 文件或回执未通过校验。等待同步完成，仍有问题时可从原存档补发。 |

升级时先停止旧程序，再分别解压新版，沿用各自的 Windows 用户和本地目录。旧版仍可交换基础请求与结果。详细回执和签收需要双方更新，历史结果可从校内端补发。补发会另存为新版本。

## 从源码运行

在 Windows x64 上安装带 Tcl/Tk 的 Python 3.13。以下 PowerShell 命令在仓库根目录执行。仅使用本地版时，可用 `requirements.txt` 代替 `link-requirements.txt`。

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r link-requirements.txt
python desktop.py
```

从“筛查本地表格”打开 [offline-demo.csv](offline-demo.csv)，或执行下面的命令。示例含两段人工构造的重复数据。报告标出单元格位置，便于回查原文件。公式、重复小数和比例关系需要结合测量、计算过程和共享对照解释，不能单凭这些线索判定学术不端。

```powershell
python -X utf8 paperbridge.py --screen offline-demo.csv
```

双机模式先运行 `fetch-sync.ps1` 准备固定版本的 Syncthing，脚本核验官方 ZIP 和程序的 SHA-256。若已有原始压缩包，可放入 `vendor` 并加 `-Offline`。获准使用的现有双向共享盘也可用作交换目录，无需运行 Syncthing。

```powershell
.\fetch-sync.ps1
python link_desktop.py
```

按[配对指南](LINK_GUIDE.txt)互换设备 ID 和配对码，启动两端后先点“测试连通”。任务收到“双向连通”后再提交论文。请勿让两个程序同时写入同一个文献库。

## 测试与打包

先安装 `link-requirements.txt` 并准备同步组件。回环测试通过本机两个独立实例传输模拟文件，不依赖校内电脑。依赖本地论文样本的用例在全新检出时会跳过。

```powershell
$env:PBL_LOOPBACK_TEST = '1'
python -X utf8 -m unittest -v
python desktop.py --self-test
python link_desktop.py --self-test
.\build.ps1
python pack.py
.\build-link.ps1
python pack_link.py
```

两个 ZIP 和各自的 `.sha256` 文件输出到项目根目录。完整解压后可运行 `self-test.cmd`。程序未做代码签名。

### 发布新版本

更新 `version.py` 与指南，提交后推送与版本一致的标签，例如 `0.1.0-rc.2`（可加前缀 `v`）。[发布工作流](.github/workflows/release.yml) 会在 Windows 运行测试并构建两份 ZIP，按更新器规则解压校验并运行自检，最后将两个包和两份校验文件发布到同一个 Release。带先行版本后缀的标签生成预发行版。只有提交或标签、没有 Release 时，更新器无法分发新包。

在打好两个包的本地仓库中可执行 `python release_check.py 0.1.0-rc.2 --packages` 验证这一步。

## 访问范围与隐私

- 仅在所在机构、网络和文献许可允许的范围内获取及传输。校内端启动文件回传时要求确认授权。取消勾选“允许回传”后仅传递任务状态和清单。遇到人机验证时等待网页自行完成，必要时由本人在浏览器中操作。
- 双机模式只同步专用交换目录。任务和文件由 AES-256-GCM 加密，配对码通过当前用户的 Windows DPAPI 保存。使用公共设备发现或中继时，服务方可能看到设备标识、地址等连接信息。
- 本机存档、收件目录和历史记录以明文保存。请勿将它们或配对码加入版本库。反馈时优先使用界面中的诊断复制功能，分享前仍请复核。
- 单文件上限 70 MiB，每篇最多 24 个附件，附件合计上限 250 MiB。网站结构、访问权限及外部数据仓库可能限制自动获取。

## 许可

项目采用 [GNU GPL v3](LICENSE)。各第三方组件按各自许可分发。便携包中包含源码、组件清单和许可说明。
