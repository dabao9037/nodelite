# NodeLite

轻量级自托管代理节点面板，支持 SOCKS5、Shadowsocks 2022、VLESS REALITY 和 Tsubasa + VLESS REALITY 叠加。

## 默认：原生 systemd，无 Docker

NodeLite 现在默认采用类似 x-ui 的原生安装：下载 GitHub Release 预构建 tarball 到 `/opt/nodelite`，不安装 Docker，也不在目标机运行 `pip`。发行包包含：

- PyInstaller one-dir 形式的 Panel、随机路径 Gateway、Netguard
- Xray Core **26.6.27**
- 四个 systemd unit：`nodelite-panel`、`nodelite-gateway`、`nodelite-xray`、`nodelite-netguard`
- Panel 仅监听 `127.0.0.1:18080`；Gateway 在公开端口监听并只转发随机 `ACCESS_PATH`
- Netguard 原生 daemon；数据库尚未创建时可启动，按节点端口限制当前活动的不同来源 IPv4/IPv6 地址数量（同一 NAT 计 1，切网可能变化），通过私有 nftables 动态集合持续 reconcile，集合满时拒绝新来源，活动超时后自动释放，退出和卸载均 rollback

支持 linux-amd64 和 linux-arm64；安装器会检测架构并优先下载最新 Release 的 `nodelite-linux-<arch>.tar.gz`。目标机只在缺少 `curl`/`tar`/`openssl`/`nftables` 等基础工具时安装少量软件包；GitHub 直连失败时会自动改用 GitHub API asset 下载。

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/dabao9037/nodelite/main/install.sh)
```

非交互安装：

```bash
curl -fsSL https://raw.githubusercontent.com/dabao9037/nodelite/main/install.sh | \
  PUBLIC_HOST=node.example.com ADMIN_USER=admin bash
```

可用 `NODELITE_VERSION=vX.Y.Z` 固定 Release。安装后执行 `node`；若已有 Node.js，绝不覆盖 `/usr/local/bin/node`，改用 `nodelite`。

菜单：

```text
1. 安装 / 更新（默认原生 systemd）
2. 修改管理员账号密码
3. 修改访问端口
4. 更换随机访问目录
5. 修改公网 IP / 域名
6. 查看状态与访问地址
7. 重启 NodeLite
8. TCPFit 网络调优（第三方，明确确认后才执行）
9. 卸载 NodeLite
10. 可选 Docker 兼容安装
11. 一键关闭 IPv6
12. 一键开启 BBR + fq
0. 退出
```

访问地址类似：

```text
http://服务器IP:随机高位端口/panel-a1b2c3d4e5f6a7b8/login
```

裸 `IP:端口` 返回 404。随机目录不是身份认证替代品，请仍使用强密码并配置防火墙。

## Docker 兼容模式

Docker Compose 仍然受支持，但不再是默认安装方式：

```bash
sudo bash install.sh docker
# 或直接运行兼容安装器
sudo bash install-docker.sh install
```

Compose 会显式设置 `RUNTIME_BACKEND=docker`；Panel 在该模式才动态导入 Docker SDK/访问 Docker API。原生模式不会导入或调用 Docker。

手动 Compose：

```bash
git clone https://github.com/dabao9037/nodelite.git
cd nodelite
cp .env.example .env
cp .env.credentials.example .env.credentials
mkdir -p data xray-config
chmod 700 data && chmod 755 xray-config
chmod 600 .env .env.credentials
docker compose up -d --build
```

## 运行后端

- `RUNTIME_BACKEND=native`（默认）：只允许固定的 `systemctl is-active/restart` 操作，服务名严格限定为 `nodelite-xray.service`、`nodelite-netguard.service`；Xray 和 Netguard 通过 `/opt/nodelite/bin` 下固定程序调用。
- `RUNTIME_BACKEND=docker`：保留原容器 exec/restart 行为。
- `/healthz` 同时要求数据库、Xray、Netguard 健康，否则返回 HTTP 503 和 `status=degraded`。
- 每次节点配置变更先用 Xray `run -test` 验证，成功后才重启 Xray；失败恢复旧配置。

## 单节点流量上限

创建或编辑节点时可选填“流量上限 (MB)”，范围为 `1..1,000,000,000`；留空表示不限。流量按 Xray 为该节点记录的**上传 + 下载累计总量**计算，`1 MB = 1024 × 1024 bytes`。

- 达到或超过上限后，NodeLite 会在后台采样周期内自动停用节点，并重建 Xray 配置、同步 Netguard。
- 累计值使用数据库持久基线，Xray/NodeLite 重启或原始 counter 回退不会归零，也不会重复计费。
- NodeLite 会记录明确的停用原因，区分手动停用、到期停用和流量超限停用；升级旧数据库时只对可由持久计数明确证明的超限节点推断为流量停用，其他旧停用节点按手动停用保守处理。
- 因流量超限自动停用的节点，提高上限且当前已用流量低于新上限时会自动启用；清除上限也会自动启用，并立即重建 Xray 配置、同步 Netguard。
- 编辑上限默认保留已使用流量。若提高后仍达到或超过新上限，节点继续停用；普通编辑、提高或清除上限都不会误启用手动停用的节点。
- “重置流量”会把面板已用量归零，同时把当前 Xray counter 记为新的原始基准，避免下一次采样重新计入历史流量；节点未到期时会自动启用，并立即重建 Xray 配置、同步 Netguard。
- 已到期节点绝不会因重置流量、提高上限或清除上限而自动启用，必须先把有效期修改到未来。

认证 API：

```text
POST /api/nodes/{id}/traffic/reset
```

## 多 IP 与节点出口

多 IP 服务器创建或编辑节点时，可在“出口 IP（可选）”选择（或手填）一个公网 IP：

- NodeLite 会为该节点生成独立的 freedom outbound，`sendThrough` 使用所选 IP；
- 该 IP 同时用于分享链接、二维码、Clash / sing-box / Base64 订阅中的节点地址；
- 留空时继续使用 `PUBLIC_HOST` 和系统默认出口；
- 面板会从本机网卡自动列出公网 IP；NAT 或未绑定到网卡的地址可手动输入。

## 订阅链接

每个节点除了分享链接和节点二维码，还有一个通用订阅链接和“订阅二维码”。地址是 `面板地址/sub/<token>`，和面板使用同一个端口和随机路径，客户端拉取时**不需要登录**。

同一个链接按客户端自动返回格式：

- 默认：分享链接的 Base64（v2rayN、v2rayNG、NekoBox、Hiddify、Shadowrocket、Karing 等）。
- User-Agent 含 `clash|mihomo|meta|stash|verge|flclash|clashx|nyanpasu|koala`，或带 `?target=clash` / `?flag=clash`：完整的 mihomo YAML（proxies、`PROXY` 选择组 + DIRECT、`MATCH,PROXY`）。
- User-Agent 含 `sing-box|SFA|SFI|SFM`，或带 `?target=singbox`：sing-box JSON 配置。
- `?target=base64` 可强制返回 Base64。

响应带 `subscription-userinfo`（已用上传/下载、流量上限、到期时间，未设置时为 0）、`profile-update-interval: 24` 和 `Cache-Control: no-store`。节点被停用、到期或流量超限时，订阅仍返回 200，但内容为空（没有可用节点），客户端仍能显示用量和到期；token 错误一律返回无内容的 404。每个来源 IP 每分钟最多 120 次请求。

订阅链接本身就是凭据：知道链接的人就能拿到节点账号。尽量通过 HTTPS 访问面板；链接泄露后在节点卡片点“重置订阅”，旧链接立即失效，客户端需要重新导入。

认证 API：

```text
POST /api/nodes/{id}/sub/regenerate
GET  /api/nodes/{id}/sub/qr
```

## Release 构建

`.github/workflows/native-release.yml` 在发布 Release 时为 amd64/arm64 构建并上传 tarball。也可以本地构建：

```bash
bash scripts/build-native-release-container.sh amd64
```

构建脚本在 manylinux2014（GLIBC 2.17）容器中创建隔离 venv，安装 `requirements-native.txt` 和 PyInstaller，生成 three one-dir 应用，然后下载并嵌入 Xray 26.6.27。容器内用 python-build-standalone 的共享库版 Python（同样 2.17 基线），因为 manylinux2014 自带的 Python 是静态编译、PyInstaller 用不了。打包前会 strip 调试符号，并**实测**包内 ELF 所需的最低 GLIBC 写进 `GLIBC_MAX`（当前 2.17），安装器据此判断；目标服务器无需 Python、pip 或编译器。

## Tsubasa + REALITY 叠加

第四个协议（协议列表最后一项），为丢包严重的线路设计：客户端先连 Tsubasa 隧道（服务端 UDP 15300-15307，FEC 纠错 + streams + look quic 伪装：会话以 Chrome 的 QUIC 握手开场、探测流量被转给真站 www.microsoft.com 应答（选未被墙且支持 HTTP/3 的站才有伪装意义），可用环境变量 TSUBASA_LOOK_SITE 换站），再在隧道内走一遍 VLESS+REALITY。内层 REALITY 入站只监听隧道网关地址 `10.9.0.1`，不直接暴露在公网；出口、流量统计、到期与流量上限都沿用 Xray 的现有机制。

- 服务端是一个 `tsubasa-tun` 网关（`nodelite-tsubasa.service`）服务全部叠加节点，每节点一个独立密码和一个隧道地址（`10.9.0.2` 起，最多 64 个）。配置由面板生成在 `/opt/nodelite/tsubasa/`（`exit.toml` / `peers.toml`），节点增删改时自动重写，内容有变化才重启网关。没有叠加节点时该服务保持静默。
- 客户端：桌面用 yamabiko（节点卡片里有现成的 yamabiko.toml 配置片段，复制即可），安卓可用 TsuXray；iOS 目前没有 Tsubasa 客户端。节点分享链接指向隧道地址，必须先连上隧道再使用。
- 暂不支持设备数限制（创建时选了会直接报错）；clash / sing-box 订阅无法表达这种链式结构，不包含叠加节点，base64 订阅包含的是隧道内链接。
- 仅支持原生模式。发行包内嵌 `tsubasa-tun` 300.07（固定版本，构建时做 SHA256 校验）。注意：Tsubasa 本体是 PolyForm Noncommercial 许可证，非商业使用免费，商业使用需要其作者授权。

## Reality 伪装目标

内置目标继续遵循“小众境外网站优先”的筛选方向，按地区分组，每个地区提供两个候选：

- 美国：Atlas Obscura（小众旅行）、Backblaze（小众云存储企业）
- 英国：SKAO（射电天文研究）、Science Museum（科学教育）
- 日本：4Gamer（游戏媒体）、Famitsu（游戏资讯）
- 东南亚：A*STAR（新加坡科研）、Visit Singapore（旅游）
- 欧洲：Fraunhofer（应用科研）、GOG（波兰游戏平台）
- 香港：HKSTP（香港科技园）、Discover Hong Kong（旅游）
- 迪拜：Visit Dubai（迪拜旅游局）、Dubai Municipality（迪拜市政府）
- 自定义

候选方向集中在学术研究、旅游、二次元、游戏和小众企业，避免把 Apple、Microsoft、BBC 等大型通用站点作为内置预设。发布前检查 DNS、443、TLS 1.3 和证书主机名匹配；Reality 目标的实际可用性仍受服务器出口与站点策略影响，部署后应使用真实客户端测试。

## DNS：屏蔽 SVCB(64) / HTTPS(65) 记录（默认开启）

安装时会在本机起一个独立的 dnsmasq 实例（机器上已有 dnsmasq 在跑时则只注入配置、不另起实例），只做一件事：**丢弃 SVCB(Type 64) 与 HTTPS(Type 65) 两类 DNS 记录**。

为什么：

- 这两类 RR 的应答里带 `ipv4hint` / `ipv6hint`（**真实地址**）和 `ech`（加密 SNI 配置）。
- 在 Fake-IP 代理体系下，客户端拿到 hint 会直接按真实 IP 连，绕过假 IP 与域名分流；`alpn=h3` 又会把流量推进 QUIC(UDP/443)，于是出口 IP 和 DNS 一起漏。
- 过滤后客户端按 RFC 9460/9461 自动回退 A/AAAA + h2，业务功能不受影响，代价只是失去 HTTP/3 与 ECH。

行为与保护：

- 依赖 dnsmasq >= 2.86（`filter-rr` 自 2.86 起提供）。版本不够时**跳过**并告警，不会把系统 DNS 改坏。
- 会把 `/etc/resolv.conf` 备份后指向 `127.0.0.1`，同时让出 53 端口：systemd-resolved 写 `DNSStubListener=no`，NetworkManager 写 `dns=none`。
- 任何一步失败立即回滚、恢复原 resolv.conf。
- 上游 DNS 沿用系统原有配置（自动剔除环回地址，不会自环）。
- 只过滤 DNS，不封 UDP/443；浏览器已缓存的 Alt-Svc 仍可能继续走 QUIC，需要时在 `chrome://net-internals/#sockets` 里 Flush sockets。

开关：

```bash
SVCB_BLOCK=0 bash install.sh install   # 本次安装不做屏蔽（默认 1 = 做）
bash install.sh dns-block        # 只开屏蔽
bash install.sh dns-status       # 看状态并实测
bash install.sh dns-unblock      # 关闭并还原
```

验证：

```bash
dig +short A     example.com @127.0.0.1   # 有答案
dig +short HTTPS example.com @127.0.0.1   # 空 = 已过滤
```


## TCPFit

TCPFit 来自 <https://github.com/Kylin010/tcpfit>，不是 NodeLite 组成部分。NodeLite 永不自动执行；菜单会先说明网络/SSH 风险并确认，再固定上游 commit、做 `bash -n` 并显示 SHA256。请准备云控制台/KVM 回退。

## 一键网络设置

- “一键关闭 IPv6”会设置 `net.ipv6.conf.all.disable_ipv6=1` 和 `net.ipv6.conf.default.disable_ipv6=1`。
- “一键开启 BBR + fq”会先确认当前内核提供 BBR，再设置 `net.ipv4.tcp_congestion_control=bbr` 和 `net.core.default_qdisc=fq`。
- 两项操作都会先提示确认，立即应用并校验结果，同时分别写入 `/etc/sysctl.d/99-zz-nodelite-*.conf` 持久化；不会覆盖其他 sysctl 文件。重复执行是幂等的。
- 也可直接执行 `sudo nodelite disable-ipv6` 或 `sudo nodelite enable-bbr-fq`；自动化环境可显式设置 `NODELITE_ASSUME_YES=1` 跳过确认。

## 测试

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements-dev.txt
PYTHONPATH=. pytest -q
bash -n install.sh install-docker.sh scripts/*.sh
python -m py_compile app/main.py netguard/netguard.py gateway/server.py native/*.py
bash scripts/test-native-smoke.sh
```

真实空目录 Compose 门禁（需要 root/Docker）：

```bash
sudo NODELITE_FRESH_INSTALL_TEST=1 bash scripts/test-fresh-install.sh
```

## License

MIT
