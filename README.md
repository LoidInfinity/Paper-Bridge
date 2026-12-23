# Paper-Bridge

**0.1.0-rc.1 · Windows x64 · 中文界面**

PaperBridge 按 DOI 查找并核对论文正文，单独保存补充材料和源数据。PaperBridge Link 在两台获准使用的电脑之间传递任务和结果。两者都可以独立运行。

| 要做的事 | 使用入口 | 说明 |
| --- | --- | --- |
| 在当前电脑获取、导入论文，或离线筛查表格 | `desktop.py` | [本地版指南](START_HERE.txt) |
| 从另一台电脑提交 DOI，查看校内处理和回传进度 | 两端都运行 `link_desktop.py` | [双机配对、补发与故障排查](LINK_GUIDE.txt) |
| 用脚本读取进度、文件清单和校验值 | 配对后运行 `link_cli.py status` | 返回 JSON，可能包含题名和本地路径 |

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

## 访问范围与隐私

- 仅在所在机构、网络和文献许可允许的范围内获取及传输。校内端启动文件回传时要求确认授权。取消勾选“允许回传”后仅传递任务状态和清单。遇到人机验证时等待网页自行完成，必要时由本人在浏览器中操作。
- 双机模式只同步专用交换目录。任务和文件由 AES-256-GCM 加密，配对码通过当前用户的 Windows DPAPI 保存。使用公共设备发现或中继时，服务方可能看到设备标识、地址等连接信息。
- 本机存档、收件目录和历史记录以明文保存。请勿将它们或配对码加入版本库。反馈时优先使用界面中的诊断复制功能，分享前仍请复核。
- 单文件上限 70 MiB，每篇最多 24 个附件，附件合计上限 250 MiB。网站结构、访问权限及外部数据仓库可能限制自动获取。

## 许可

项目采用 [GNU GPL v3](LICENSE)。各第三方组件按各自许可分发。便携包中包含源码、组件清单和许可说明。
