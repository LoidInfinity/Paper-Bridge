# 从源码运行和维护 PaperBridge

日常使用请先看 [图形界面入门](../README.md)。下面的命令面向 Windows x64 上的开发者和能运行 Python 的智能体。在仓库根目录或标准包的 `source` 目录打开 PowerShell。两个位置都有三个入口和 `requirements.txt`。

## 准备环境

使用包含 Tcl/Tk 的 Python 3.13 x64。以下命令创建独立的虚拟环境。如果系统限制脚本执行，请遵循单位的软件管理要求。

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -X utf8 paperbridge.py --version
python -X utf8 link_cli.py --help
```

仅做本地获取和表格筛查时，直接运行 `python desktop.py`。如果需要内置双机同步，或准备运行完整自检和构建程序，请先执行下方命令。它从 Syncthing 官方仓库获取指定版本，并验证 ZIP 和 EXE 的 SHA-256。

```powershell
.\tools\fetch-sync.ps1
```

已有原始压缩包时，把 `syncthing-windows-amd64-v2.2.0.zip` 放到 `vendor`，改用 `.\tools\fetch-sync.ps1 -Offline`。指定组件校验失败时不要绕过检查。

## 从入口找到实现

| 入口 | 负责的操作 | 主要实现 |
| --- | --- | --- |
| `python desktop.py` | 启动 Windows 界面 | [本地获取](../ui/desktop.py)、[文献桥窗口](../ui/link_desktop.py)、[连接管理和页面切换](../ui/unified.py) |
| `python paperbridge.py` | 本地查找、下载、核验、筛查 | [收集器](../acquisition/collector.py)、[来源解析](../acquisition/sources.py)、[表格筛查](../acquisition/screening.py) |
| `python link_cli.py` | 默认连接的发起端命令行 | [命令与 JSON 输出](../bridge/cli.py)、[任务和签收](../bridge/core.py)、[配对连接](../bridge/connections.py) |

| 目录 | 修改哪类问题时先看这里 |
| --- | --- |
| [acquisition](../acquisition/) | 文章页、浏览器回退、附件、访问间隔、PDF 匹配和版本判断 |
| [bridge](../bridge/) | 设备配对、任务队列、加密交换、文件清单、连接状态和回执 |
| [ui](../ui/) | Windows 操作界面、页面间转交、日志窗口和更新按钮 |
| [safety](../safety/) | 输入边界、隔离、风险提示和脱敏诊断 |
| [updater](../updater/) | GitHub 发布选择、下载校验、安装及回退 |
| [tests](../tests/) | 单元测试、模拟文献、临时配对和本机回环 |
| [tools](../tools/) | 获取同步组件、构建 EXE、生成 ZIP、验证发布包 |
| [samples](../samples/) | 示例 DOI 列表和人工构造的离线测试表格 |
| [docs](./) | 安装、配对、智能体操作和开发说明 |

从旧代码迁移时，常用入口命令保持不变。模块导入使用新路径，例如 `from acquisition.collector import Collector`、`from bridge.core import Bridge`、`from updater.install import apply_archive`。图形界面和命令行共用 [version.py](../version.py)。源码运行时默认文献库仍在入口脚本旁的 `library`，可执行程序使用自身目录下的 `library` 或用户选择的路径。

## 先离线验证

```powershell
python -X utf8 paperbridge.py --screen .\samples\offline-demo.csv -o .\library
$env:PBL_LOOPBACK_TEST = '1'
python -X utf8 -m unittest discover -v
python desktop.py --self-test
```

示例会生成 `review.html` 与 `review.json`，应有两条局部重复。回环用本机的两个临时实例传输模拟文件，不提交到真实校内端。依赖未随仓库分发的论文和表格的测试会跳过。桌面自检成功时退出码应为 0。

## 构建并检查标准包

```powershell
.\tools\build.ps1
python tools\pack.py
python tools\release_check.py 0.2.0-rc.2 --packages
```

版本参数应与 `version.py` 一致。构建生成 `release\PaperBridge.exe`。打包在项目根目录生成 `PaperBridge-版本号-Windows-x64.zip` 和同名 `.zip.sha256`。校验脚本检查压缩包和清单，然后从临时目录运行 EXE 离线自检。不要将自己的文献库、配对配置、日志或本机构建产物提交到仓库。

新增或移动模块时，同时检查 [打包清单](../tools/pack.py)、[构建脚本](../tools/build.ps1)、测试中的模拟导入路径和用户文档。0.2.0 系列更新器要求保留 `source/version.py`，应用源码放在 `source/文件` 或 `source/包名/文件`。目录层级变化要用旧更新器验证兼容性。

## 发布约定

普通 `main` 提交不创建版本。正式发版时先核对版本号、说明和测试结果。发布标签与 `VERSION` 相同，数字开头，不加 `v`。[发布工作流](https://github.com/LoidInfinity/Paper-Bridge/blob/main/.github/workflows/release.yml) 在 Windows 上测试、构建并核验标准包。带 `rc` 后缀的版本会标记为预发行版。手动重跑也需要选择对应标签，不能覆盖既有发行版。
