# Robot Shell Android 镜像管理

`robot-shell-images` 是 Arch Linux 软件包，提供 `robot-images` 命令。适用于用 Moto Blanc 安装器安装的 Robot Shell 和 LineageOS 23.2。软件包本身不含 Android 镜像，安装和升级软件包都不会重启容器或设备。

## 安装

在已配置 Renegade 软件源的手机上运行以下命令。

```sh
sudo pacman -S robot-shell-images
```

## 查看与更新

```sh
robot-images status
robot-images verify
robot-images check
sudo robot-images update
```

`status` 显示已安装、待生效、可回滚的版本和最近一次更新失败的原因。`verify` 读取整套镜像，按版本文件核对两份 SHA-256。`check` 和 `update` 读取与安装器共用的 [R2 镜像清单](https://blanc-ota.hcgstudio.com/robot-shell/moto-blanc/manifest.json)。默认跟随已装的 Vanilla 或 GApps 分支。可用 `--manifest /path/to/manifest.json` 指定可信的本地清单。

- 同一日期的构建按 system 和 vendor 摘要区分。两份摘要都相同时跳过下载，仍需重装可使用 `sudo robot-images update --reinstall`。
- 需要切换分支时先备份 Android 数据，再显式指定 `sudo robot-images update --variant gapps` 或 `--variant vanilla`。安装不同分支或回退系统可能导致已有应用和数据不兼容。
- 离线安装使用 `sudo robot-images install /path/to/image.tar.zst --sha256 "$SHA256"`。请从可信发布清单取得完整摘要。该命令允许安装较旧构建。分支与当前不同时需指定 `--variant`。
- 安装前请预留压缩包和解包后镜像所需的空间，当前发布版建议至少 4 GiB。已保存的上一版本会保留到下次切换成功。

**显示 Staged 后，请保存工作并正常重启整台设备。** 请勿手动重启容器、显示管理器或执行 `waydroid init -f`。只重启 Android 无法应用更新。

## 撤销与恢复

```sh
sudo robot-images cancel
sudo robot-images rollback
```

两个命令按需单独使用。重启前用 `cancel` 撤销待执行的操作。更新生效后，用 `rollback` 安排下一次开机恢复上一套镜像。回滚仅包含 system 和 vendor，不备份或还原 Android 用户数据。Waydroid 重新初始化会重建可写系统覆盖层，原配置脚本也会清理 Android 软件包解析缓存。

启动阶段若镜像校验或配置失败，会尝试恢复原镜像并记录错误。若已完成初始化，但进入 Android 后出现问题，请通过 Linux 终端或 SSH 执行 `sudo robot-images rollback`，然后重启整机。排障时可查看 `journalctl -b -u robot-waydroid-init.service`。如果容器状态无法确认、文件系统仍有挂载或无法安全恢复，启动流程会阻止容器和桌面继续加载。

## 运行方式

命令只管理 `/usr/share/waydroid-extra/images` 下的 `system.img`、`vendor.img` 和 `robot-lineage-version.txt`。此包不管理通用 Waydroid OTA 目录或系统分区。

下载来源限于安装器所用的 HTTPS 发布路径。校验以清单提供的 SHA-256 为准，发布清单本身依赖 HTTPS 和 R2 存储桶的可信度。暂存目录和事务记录保存在同一文件系统的 `.robot-shell-images` 内。切换要求文件系统支持原子目录交换，安装器默认的 ext4 支持该操作。

systemd 配置随包安装，无需单独启用服务。`robot-waydroid-init.service` 在新一次 Linux 启动时检查容器与挂载状态，复核待安装镜像，原子交换目录，然后以 `--no-restart` 调用现有配置程序。配置子进程无法通过系统总线提前唤起容器。初始化限时 90 秒，整个服务限时 5 分钟。只有初始化成功后，容器和桌面才能继续启动。若在目录交换后、提交前断电，下次启动会识别原目录并恢复。

## 构建与测试

打包脚本位于 [moto-blanc-dev/pkgbuilds](https://github.com/moto-blanc-dev/pkgbuilds/tree/main/robot-shell-images)。在装有 Python 3.14 和 GNU coreutils 的 Linux 环境下可以直接运行离线测试并检查安装内容。

```sh
make check
make install DESTDIR="$(mktemp -d)"
```

## 发布 Android 镜像

每个分支只保留一条最新记录。更新工具和安装器都直接读取同一份 R2 清单。GitHub 仓库只维护代码、安装选项和生成工具。

1. 准备 Vanilla 和 GApps 两个 `.tar.zst` 文件及各自的 `.sha256`。
2. 运行 `python3 generate_manifest.py "$VANILLA" "$GAPPS" -o manifest.json`。生成器按顺序解包并验证两套镜像，临时目录需容纳较大的一套。
3. 先将归档上传至 `blanc-ota/robot-shell/moto-blanc/`，从公开地址核对两个文件的大小和 SHA-256。
4. 最后上传 `manifest.json` 到同一目录，设置 `Cache-Control: no-cache, max-age=0, must-revalidate`。无需同步修改安装器或发布 Linux 软件包。
