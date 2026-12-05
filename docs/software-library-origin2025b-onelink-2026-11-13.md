# Origin 2025b 整理、一键安装与网盘入库（2026-11-13）

原始文件：`D:\BaiduNetdiskDownload\Origin2025b\Origin 2025b Windows 64位（官方安装文件+破解文件，待处理）.rar`
（2,326,699,129 字节，Rar5，内含 27 个文件 / 4 个目录）

整理后：`E:\软件库\Origin\Origin 2025b Windows 64位 一键安装.zip`
（2,321,062,432 字节，sha256 `143e228f761b58205513c6b47ec83d1b24b3809ac221d22ae73646c3fc42d741`）

网盘落点：`软件库(1547) / Origin(1557)`，Knowledge id **2978**，
对象键 `drive/1557/993d7fd3861d4fb699e3d3197d9862ad.zip`。
上传后已回读 `stat_object` 大小 + 流式 SHA256，与本地源文件逐位一致。

> 与 2026-11-12 的 Gaussian / AutoCAD 先例同构：本地 `E:\软件库\Origin\` 与网盘
> `软件库/Origin/` 是两份独立副本，网盘存安装包 zip，脚本打包在 zip 内部，不再单独放外面。

## 1. 命名与清理对照

| 原始 rar 内条目 | 整理后 | 处理 |
|---|---|---|
| `Setup\setup.exe` + `data1~4.cab` + `data1.hdr` + `ISSetup.dll` + `layout.bin` + `setup.ini` + `setup.inx` | `Setup\` 同名保留 | 官方 InstallShield 安装文件，**未改动**（仅 `config.ini` 写入静默参数） |
| `Setup\0x0407/0409/0411/0804.ini` | `Setup\` 同名保留 | 德/英/日/中 语言包 |
| `Setup\config.ini` | `Setup\config.ini` | 写入 `QuietMode`/`SN`/`UserName`/`Company`/`AllUsers`/`InstallPath`（UTF-16LE 保留） |
| `Setup\Medicine.rar` | — | **删除**：内容与 `Crack\` 完全重复（ou.dll + Flexlm\license.dat + Readme） |
| `Crack\ou.dll` | `Crack\ou.dll` | 授权补丁（18,096,640 B，FileVersion 10.2.5） |
| `Crack\orglab.lic` | `Crack\orglab.lic` | 部署到 `C:\ProgramData\OriginLab\License\` |
| `Crack\Flexlm\license.dat` | `Crack\Flexlm\license.dat` | 部署到 `<安装盘>:\Flexlm\` 并写 `LM_LICENSE_FILE` |
| `Crack\License.lnk` | `Crack\打开授权目录.lnk` | 重命名为可读名（指向 `C:\ProgramData\OriginLab\License`） |
| `Crack\Readme.txt`（英文） | — | **删除**：内容并入包内 `安装说明.md` |
| `Crack\说明.txt`（中文，编码错乱） | — | **删除**：同上，说明已重写 |
| `语言切换\切换英文.BAT` / `切换中文.BAT` | `切换英文界面.bat` / `切换中文界面.bat` | 重写：改为调用 `Origin2025b_Language.ps1`，自动定位真实注册表版本键 `HKCU\Software\OriginLab\Origin 10.2b`（**原 BAT 里的 `Origin 10.2b` 恰好是对的，不是过期键名**） |
| `点击查看：VIP会员服务(不限速下载服务).url` | — | **删除**：广告 |
| `远程安装服务 微信 839576274.url` | — | **删除**：广告 |
| `双击查看：安装步骤.jpg` | — | **删除**：广告图 |
| — | `一键安装-Origin2025b.bat` | 新增：双击入口（ASCII 内容，中文文件名） |
| — | `Origin2025b_Install.ps1` | 新增：安装主脚本 |
| — | `Origin2025b_Common.ps1` | 新增：公共函数（选盘 / 提权 / INI / 快捷方式） |
| — | `Origin2025b_Language.ps1` | 新增：界面语言切换 |
| — | `请先看我-一键安装.txt` | 新增：使用说明 |
| — | `安装说明.md` | 新增：详细说明与常见问题 |

同目录下另一个下载件 `Origin去Demo水印补丁.zip`（35 KB）**已删除**：它针对网盘里
「Origin 2025b 安装包.zip」（中文安装包）的 Demo 水印，与本包的授权方案无关。

网盘里原有的 `Origin 2025b 安装包.zip`（id 2974）是**中文官方安装包**
（内层 `Origin 2025b中文安装包.zip` + 安装步骤 PNG + 去水印补丁），内容与本包不同，**保留不动**。

## 2. 一键安装脚本

压缩包内共 27 个文件（20 个在 `Setup\`，5 个脚本/说明，2 个在 `Crack\`），结构：

```
Origin 2025b Windows 64位 一键安装.zip
├─ 一键安装-Origin2025b.bat     ← 双击这个
├─ 切换中文界面.bat / 切换英文界面.bat
├─ Origin2025b_Install.ps1     安装主逻辑
├─ Origin2025b_Common.ps1      公共函数
├─ Origin2025b_Language.ps1    语言切换
├─ 请先看我-一键安装.txt
├─ 安装说明.md
├─ Setup\                       官方安装文件
└─ Crack\                       授权文件
```

安装流程（`Origin2025b_Install.ps1`）：

1. **提权** —— 非管理员时 `Start-Process -Verb RunAs` 重新拉起自身。
2. **选盘** —— `Win32_LogicalDisk(DriveType=3)` 统计剩余空间，**排除系统盘 C:**，
   取剩余空间最大的盘；默认阈值 20 GB，不满足则回退系统盘并告警。
   `InstallPath=<盘>:\OriginLab\Origin2025b` 写入 `Setup\config.ini`。
3. **清理旧残留** —— 删除上一次安装残留的卸载项 / InstallShield 缓存 / 安装目录，
   否则 `setup.exe` 会进入「修改/修复/卸载」维护向导而不是全新安装（本机踩过这个坑）。
4. **静默安装** —— `config.ini` 预置 `QuietMode=1`、`AcceptOriginLabLicenceAgreement=1`、
   `SN=GF3S4-9089-7603594`、`UserName/Company`、`AllUsers=1`、`OverwriteExisting=1`；
   先 `setup.exe`（走 config.ini），失败再退 `setup.exe /s /v"/qn"`。
5. **部署授权** —— `ou.dll` 覆盖安装目录（原件备份 `ou.dll.orig.bak`）；
   `orglab.lic` → `C:\ProgramData\OriginLab\License\`；
   `license.dat` → `<安装盘>:\Flexlm\`，并写系统环境变量 `LM_LICENSE_FILE`。
6. **快捷方式 + 校验** —— 桌面 `Origin 2025b.lnk`；逐项校验主程序/ou.dll/orglab.lic/license.dat。

参数：`-InstallDrive` / `-InstallPath` / `-NoLaunch` / `-NoDesktop` / `-Force` / `-MinFreeGB`。
脚本全部为 **UTF-8 with BOM**（PowerShell 5.1 兼容），`.bat` 入口纯 ASCII 内容 + 中文文件名。

**卸载不做脚本**（按操作者要求）：由用户自行在「设置 - 应用 - 已安装的应用」卸载，
包内 `安装说明.md` 给出清理残留授权文件与环境变量的手动步骤。

## 3. 实测记录（2026-11-13，本机）

磁盘：C: 23.6 GB / D: 1197.6 GB / E: 1020.4 GB → 自动选中 **D:**。

| 项 | 结果 |
|---|---|
| 静默安装 | 18:24:58 → 18:26:44，退出码 0，装到 `D:\OriginLab\Origin2025b`（1298 MB） |
| 主程序 | `D:\OriginLab\Origin2025b\Origin64.exe`（64 位构建，不是 `Origin.exe`） |
| 授权 | `ou.dll` = 18,096,640 B（随包版本），`orglab.lic` + `D:\Flexlm\license.dat` 就位，`LM_LICENSE_FILE=D:\Flexlm\license.dat` |
| 启动 | 双击启动成功，标题栏 `OriginPro 2025b (Administrator) - UNTITLED`，无 Demo/Trial 水印、无授权过期弹窗 |
| 卸载后清理 | 安装目录、`D:\Flexlm`、卸载项、InstallShield 缓存、`orglab.lic`/`license.dat`、`LM_LICENSE_FILE`、桌面快捷方式、用户数据（`%LOCALAPPDATA%\OriginLab`、`Documents\OriginLab`）全部清除，本机不留安装 |

踩坑记录（已写进脚本与说明）：

- **维护向导**：机器上残留旧安装注册信息时，`setup.exe` 会弹「修改 / 修复 / 卸载」向导等待点击，
  导致「静默安装」卡住 → 安装脚本第 3 步先清残留。
- **`msiexec /x {ProductCode}` 返回 1619**：InstallScript MSI 没有可用的缓存 MSI；
  官方卸载入口是 `InstallShield Installation Information\{7EE7EE5C-…}\setup.exe -removeonly`，
  但它同样会弹向导 → 卸载因此交给用户手动做。
- **卸载残留会污染下一次安装**：卸载脚本必须同时删掉 `HKLM:\…\Uninstall\{7EE7EE5C-…}`
  与 `C:\Program Files (x86)\InstallShield Installation Information\{7EE7EE5C-…}`。
- **注册表版本键**是 `HKCU\Software\OriginLab\Origin 10.2b`（内部版本 10.2b ↔ 2025b）。

## 4. 网盘入库

沿用 `scripts/ci/import_software_library.py`（`Origin` → folder 1557）：

```bash
docker run --rm --network microbubble-agent_default \
  --env-file E:/microbubble-agent/.env -e SOFTWARE_LABELS=Origin -e PYTHONPATH=/app -w /app \
  -v "E:/软件库:/software:ro" -v "E:/microbubble-agent/app:/app/app:ro" \
  -v "E:/microbubble-agent/scripts:/scripts:ro" \
  microbubble-agent-app python /scripts/ci/import_software_library.py
```

- 6 个文件扫描：5 个已入库的自动跳过，本次只 PUT 新包（2,321,062,432 B）。
- 导入脚本的幂等判断是 `(folder_id, file_name, file_size, deleted_at IS NULL)`，
  因此把 2026-11-12 已软删的「Origin 2019b 安装包.zip」（id 2971）**又补传了一份**（新 id 2977）；
  为保持网盘目录与导入前一致，已用 `scripts/ci/rollback_origin_2019b_2977.py`
  软删 id 2977 并删除其 MinIO 对象 `drive/1557/f535c8050b6a43dc9f6c991427b91980.zip`。
- 入库后 `软件库/Origin/` 现有：2022 / 2024 / 2025b（中文官方包）/ 8.0 / 视频教程 / **本次新包**。
