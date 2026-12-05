# Gaussian 16W 整理、检测与网盘入库（2026-11-12）

原始文件：`D:\BaiduNetdiskDownload\Gaussian16W.zip`（682,490,485 字节，下载站打包）
整理后：`E:\软件库\Gaussian\Windows 安装包\Gaussian 16W Rev A.03 Windows 64位.zip`
（682,501,303 字节，sha256 `abc574aa92d808ff481a116f0d7bdb3decd7b7e4033b3f2a034b239c87c5d23d`）

网盘落点：`软件库(1547) / Gaussian(1554) / Windows 安装包(1555)`，
Knowledge id **2962**，对象键 `drive/1555/4904c2dcff25427cb31c3aaf810646ac.zip`。
上传后已回读 `stat_object` 大小 + 流式 SHA256，与本地源文件逐位一致。

## 命名对照

| 原始 zip 内条目 | 整理后 | 说明 |
|---|---|---|
| `setup.exe` | `setup.exe` | Gaussian 16W 官方 NSIS 安装器（681.7 MiB 主体） |
| `autorun.inf` | `autorun.inf` | 光盘自动运行描述（LABEL=Gaussian 16W） |
| `点击查看：安装步骤.jpg` | `安装步骤.jpg` | 安装步骤说明图 |
| `点击下载：更多免费软件、游戏、视频.url` | — | 下载站推广链接，未纳入 |
| `点击查看：下载声明.url` | — | 下载站声明链接，未纳入 |
| `点击查看：管家官网.url` | — | 下载站工具推广链接，未纳入 |

与 AutoCAD 前例一致：本地 `E:\软件库\Gaussian\` 与网盘 `软件库/Gaussian/` 为两份独立副本，
网盘存安装包 zip，解包后的工作副本不入库。

## 可用性检测（2026-11-12 实测）

| 项 | 结果 |
|---|---|
| 原始 zip 完整性 | 6/6 成员 CRC 通过（`testzip() -> None`），无路径穿越 |
| 安装器解包 | NSIS-2，解出 **2513 个文件 / 1.9 GB**，含完整 `tests/amd64`（1200+ 回归用例）与 `doc/` |
| PE 完整性 | 全部 **116 个 exe/dll** 均为有效 PE（MZ + PE 签名） |
| 版本 | **Gaussian 16 Revision A.03 WIN64**（`g16w.exe` ProductVersion；输出尾部 `Version=EM64W-G16RevA.03`） |
| 实算验证 | 解包目录直接运行 `g16.exe` 跑水分子 `#p HF/STO-3G` 单点：**Normal termination**，`HF=-74.9632835`，CPU 2.0 s / 墙钟 0.5 s |
| 安装前提 | 安装器交互表单要求 Name / Company / **Serial**（Gaussian 官方 license 流程） |

说明：
- 实算是在临时解包目录完成的，**未执行安装、未写入系统**；测试产物（`Gau-*.inp` / `.chk` / `.out`）已清理。
- 安装包内的 `setup.exe` 无数字签名、无版本资源（NSIS 打包的常见形态），其内部文件为原版 Gaussian 16W 发行内容。
- 原始下载文件 `D:\BaiduNetdiskDownload\Gaussian16W.zip` 保持原样未动。

## 自动安装脚本（2026-11-12）

位置：**打包在 `E:\软件库\Gaussian\Windows 安装包\Gaussian 16W Rev A.03 Windows 64位.zip` 内**
（与 `setup.exe` 同级）。本地软件库与网盘都只保留这一个压缩包，脚本不再单独放外面。

参照 `E:\软件库\COMSOL\COMSOL*.zip` 内 `COMSOL*_AutoInstall.bat` +
`COMSOL_AutoInstall_Common.bat` 的结构编写（版本入口 + 通用逻辑 + 管理员提权 +
静默部署 + 退出码判定），改为适配 Gaussian 16W 的 NSIS 安装包。

压缩包内共 10 个文件：

| 文件 | 作用 |
|---|---|
| `请先看我-一键安装.txt` | 醒目的使用说明，第一行写明双击哪个文件 |
| `一键安装-Gaussian16W.bat` | 双击入口（ASCII 内容，中文文件名） |
| `Gaussian16W_Install.ps1` | 安装主逻辑 |
| `Gaussian16W_Common.ps1` | 公共函数（找包/解包/校验/快捷方式/注册表） |
| `一键卸载-Gaussian16W.bat` + `Gaussian16W_Uninstall.ps1` | 卸载 |
| `安装说明.md` | 详细参数说明 |
| `setup.exe` / `autorun.inf` / `安装步骤.jpg` | 原始安装内容 |

安装流程（`Extract` 默认模式，不需要管理员）：
解压后脚本与 `setup.exe` 同级直接使用 → 7-Zip 解包到
`E:\Gaussian16W`（2513 文件 / 1.87 GB）→ 创建开始菜单/桌面快捷方式 →
注册当前用户卸载项 → 运行水分子 HF/STO-3G 测试，必须出现
`Normal termination of Gaussian 16` 才算成功。

另有 `-Mode Setup`：调用官方 `setup.exe /S /D=<dir>` 静默安装（需要管理员，
脚本自动请求 UAC 提权；路径不能含空格）。

实测（2026-11-12）：
- 安装脚本 `Extract` 模式装到 `E:\_g16w_test`：2513 文件 / 1.87 GB，
  测试计算通过 `HF=-74.963`，退出码 0。
- 通过 `安装-Gaussian16W.bat` 入口同样安装成功（文件数/体积一致）。
- 卸载脚本清理后目录、快捷方式、注册表项均无残留。
- `-Mode Setup` 未在当前非管理员会话实测（需要 UAC 确认，脚本会自提权）；
  NSIS 安装器的 manifest 已确认 `requireAdministrator`。

### 独立环境端到端复测（2026-11-12 19:11）

全程通过 bat 入口（`G16W_NOPAUSE=1`），安装到独立目录
`E:\_g16w_e2e_test`，验证后由卸载脚本删除：

| 项 | 结果 |
|---|---|
| 安装产物 | 2513 文件 / 1.87 GB，`g16.exe` + `g16w.exe` 齐全 |
| 开始菜单快捷方式 | 已创建 ✓（桌面未创建，使用了 `-NoDesktop`） |
| 卸载注册项 | HKCU 项存在，DisplayVersion = `Gaussian 16 Revision A.03 WIN64` |
| 计算 1 | 水分子 HF/STO-3G 单点：exit=0，`Normal termination`，HF=-74.9632835 |
| 计算 2 | 水分子 B3LYP/6-31G(d) 几何优化：exit=0，`Normal termination`，HF=-76.4089539 |
| 卸载后残留 | 目录 / 快捷方式 / 注册表项 / g16 进程：全部为 0 |

### 脚本并入压缩包后的复测（2026-11-12 19:16）

按用户要求把脚本打进压缩包（与 `setup.exe` 同级），并新增
`请先看我-一键安装.txt` 与 `一键安装-Gaussian16W.bat` 命名。新包
`682,527,556` 字节（sha256 `1fac4198…`），zip 内 10 个文件，CRC 全通过。

复测流程：解压新包到临时目录 → 运行 `一键安装-Gaussian16W.bat -InstallDir
E:\_g16w_zip_test -NoDesktop` → 安装 2513 文件 / 1.87 GB，快捷方式与卸载项正常 →
独立运行水分子 HF/STO-3G：exit=0、`Normal termination`、HF=-74.9632835 →
`一键卸载-Gaussian16W.bat` 清理后目录/快捷方式/注册表全部为 0。

网盘同步：旧包（id 2962）与旧「自动安装」文件夹（id 1556，6 个文件）已软删并删除
MinIO 对象；现网盘 `软件库/Gaussian/Windows 安装包/` 只有新包（id 2969）。

⚠️ 测试中临时验证脚本首次因 **UTF-8 无 BOM** 被 PowerShell 5.1 按 GBK 解析而报
「表达式中缺少右 )」（类 20.216 第 4 形态）；正式脚本全部带 BOM，不受影响。
