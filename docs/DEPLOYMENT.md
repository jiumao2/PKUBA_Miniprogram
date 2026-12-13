# PKUBA 生产部署、回滚与恢复

本文是 PKUBA 生产部署技术规范。仓库门禁与授权顺序见 [`WORKFLOW.md`](../WORKFLOW.md)，
数据恢复细节见 [`BACKUP_AND_ARCHIVE.md`](BACKUP_AND_ARCHIVE.md)。发布级实现不等于生产
操作授权；服务器、GitHub 设置、标签、DNS、微信和数据动作仍须对精确目标获得授权。

## 固定生产拓扑

生产只在全新 `/opt/pkuba/production` 命名空间建立，不迁移、复制或接管旧 QA/demo 卷：

| 项目 | 固定名称或路径 |
| --- | --- |
| 根目录 | `/opt/pkuba/production` |
| 部署状态 | `/opt/pkuba/production/deploy` |
| 日常/周备份 | `/opt/pkuba/production/backups/{daily,weekly}` |
| Compose project | `pkuba-gateway`、`pkuba-data`、`pkuba-blue`、`pkuba-green` |
| 网络 | `pkuba-prod-runtime` |
| 数据卷 | `pkuba-prod-postgres`、`pkuba-prod-media`、`pkuba-prod-archives` |
| Caddy 卷 | `pkuba-prod-caddy-data`、`pkuba-prod-caddy-config` |

`admin.pkuba.cn` 承载管理站，`api.pkuba.cn` 只承载 `/api/*`，`pkuba.cn` 和 `www.pkuba.cn`
永久 301 到管理站，保留路径和查询参数。各入口均使用 HTTPS 并发送 HSTS；域名须解析到网关，
证书由 Caddy 自动管理。API 域名上的非 API 路径返回 404，不提供第二个管理站入口。

蓝绿槽位的管理站 Caddy 将归档暂存卷只读挂载到独立于站点根目录的
`/srv/private-archives`。仅对通过 Django 鉴权的下载响应执行内部文件交接，
不挂载私有媒体卷。下载与续传合同见[备份与赛季归档](BACKUP_AND_ARCHIVE.md#浏览器下载与续传)。

PostgreSQL 17 和 Caddy 2.10 的官方多架构 index 先由 release workflow 复制到项目 GHCR，
再按同一个不可变 digest 使用；服务器不会直接拉取可变官方标签。release manifest 同时记录
来源 digest、GHCR 镜像、应用镜像、tag 和 commit。API 生产镜像不包含测试、fixture、demo
或开发依赖。

## 首次启动前门槛

- `main` 受保护并启用 PR-only、会话解决、strict `backend`/`frontend`/`openapi`、线性历史、
  禁止 force-push/delete。当前没有非作者审核人，required approval 为 0，人工门槛是独立测试
  对精确 PR head SHA 的 `ACCEPTED_FOR_MERGE`；不得虚构 CODEOWNER 审批。
- `v*` tag ruleset 和最小可审计 break-glass 已在 GitHub 实际启用。当前 `production`
  Environment 只限制 `v*` 标签来源，没有 required reviewer；推送标签会自动部署。
- CodeQL、dependency review、Dependabot 和 required CI 全绿；候选已完成独立验收。
- 服务器为全新生产命名空间，数据卷不存在；可用空间至少 15 GiB。任何发布过程中低于
  10 GiB 都硬阻断。
- DNS、证书、GHCR 读取、服务器只读 Deploy Key、Actions 专用 SSH key 与 known-hosts
  已从可信渠道核对。
- `/opt/pkuba/production/.env` 为 `root:root 0600`，包含数据库、Django、微信、邮件等
  运行配置；密钥不进入命令、日志、截图或仓库。Qwen 和邮件 worker 未获授权时保持关闭。

## 稳定版本空库启动

首先由已验证的 `main` 创建严格匹配 `vMAJOR.MINOR.PATCH` 的稳定版本标签，等待 release workflow
生成带 revision 标签的 API/Web digest，并在可信管理机准备 Actions 公钥和服务器只读仓库私钥。
服务器 root 会话预先建立并核对 GitHub host key，然后使用当前发布版本运行（以下以 `v1.0.2` 为例）：

```bash
sudo /usr/bin/bash /root/pkuba-prod-tools/bootstrap-server.sh \
  --deploy-public-key-file /root/pkuba-actions.pub \
  --github-read-key-file /root/pkuba-github-readonly \
  --release-tag v1.0.2 \
  --release-commit 0123456789abcdef0123456789abcdef01234567 \
  --api-image ghcr.io/jiumao2/pkuba-api@sha256:API_DIGEST \
  --web-image ghcr.io/jiumao2/pkuba-web@sha256:WEB_DIGEST
```

脚本在任何生产写入前拒绝预发布、构建后缀、分支名或缺少版本段的标签，也拒绝既有 state
和数据卷，并核对 tag、commit、镜像 revision、固定基础镜像和磁盘空间。随后创建 root-owned
namespace、卷、网络、受限部署账号和 systemd，在维护状态启动 PostgreSQL、执行迁移与
`check --deploy`。数据库必须没有赛季或合成数据。

脚本会在终端依次交互调用 `bootstrap_first_superadmin` 和
`bootstrap_admin_registration_policy` 一次。前者输入确认、用户名和两次密码；后者输入既有
超级管理员用户名和两次全局管理员邀请码。两条命令都使用事务和 PostgreSQL advisory lock，
拒绝重复或并发初始化并写不可变审计；密码和邀请码不通过参数、环境变量或标准输出传递，
数据库只保存摘要。之后以管理站正式流程配置赛季和账号，管理员注册本身不依赖赛季状态。

从仍使用旧赛季邀请码字段的既有数据库升级时，须在切换新入口前保持 maintenance，并以候选
API 镜像交互运行同一个 `python manage.py bootstrap_admin_registration_policy`；操作人输入新的
全局邀请码，确认策略存在且审计已写入后才能继续切流。旧赛季字段按 expand/contract 暂留但
不再由 API 或页面读取；不得把明文邀请码放入 `.env`、命令参数、日志或导出文件。

初始 blue 栈、gateway、readiness 和 UFW 22/80/443 验证成功后才解除 maintenance。
bootstrap 会安装受限部署账号，但**不会关闭密码认证**；这避免尚未从可信管理机验证部署私钥时
把唯一恢复通道提前切断。

bootstrap 成功后，保持当前 root 恢复会话开启。先在可信管理机用将继续保留的 root maintenance
私钥完成一次禁用密码回退的真实登录，并从同一私钥取得 SHA256 指纹：

```bash
root_key_fingerprint=$(
  ssh-keygen -lf <(ssh-keygen -y -f /secure/pkuba-root-maintenance) -E sha256 \
    | awk 'NR == 1 {print $2}'
)
ssh -F /dev/null -p 22 -i /secure/pkuba-root-maintenance \
  -o BatchMode=yes -o IdentitiesOnly=yes -o IdentityAgent=none \
  -o PreferredAuthentications=publickey -o PasswordAuthentication=no \
  -o KbdInteractiveAuthentication=no -o StrictHostKeyChecking=yes \
  -o UserKnownHostsFile=/secure/pkuba-known-hosts \
  -o GlobalKnownHostsFile=/dev/null root@203.0.113.10 true
```

只有该 root key-only 登录成功后，才从同一可信管理机运行部署账号探针，并显式传入刚验证的
root key 指纹：

```bash
bash scripts/prod/verify-deploy-ssh.sh \
  --host 203.0.113.10 \
  --port 22 \
  --user pkuba-deploy \
  --private-key-file /secure/pkuba-actions \
  --known-hosts-file /secure/pkuba-known-hosts \
  --root-key-fingerprint "$root_key_fingerprint"
```

探针强制使用 publickey、只读取指定 known-hosts、关闭密码、keyboard-interactive 和 agent 回退，
并验证精确 nonce 回显、任意命令拒绝、PTY 不可获得和远程转发被拒绝。`verify` 只能通过实际
root `sshd` 会话调用 root helper；证明同时绑定 nonce、服务器时间、唯一 `authorized_keys`
整行哈希、公钥指纹和 forced-command 路径，未特权部署账号在本机直接调用 helper 不会生成证明。
部署账号的 home、`.ssh` 和 `authorized_keys` 均由 root 管理，账号不能替换已验证公钥。

全部探针通过后，脚本会打印带 64 位 nonce 的一次性命令；在 15 分钟内保持当前 root 会话，
确认已验证指纹对应的 root maintenance key 和阿里云控制台恢复入口仍可用，再执行探针打印的、
同时带 `--root-key-fingerprint` 与 `--confirm-console-recovery` 的精确命令。root-only finalizer
会核对新鲜证明、该精确 root key 指纹和精确
`restrict,command=...` 约束，以原子替换写入词法顺序最前的 sshd drop-in，依次执行
`sshd -t`、reload 和 root 有效配置回读，并确认 `PubkeyAuthentication yes`；成功证据会记录
已验证的 root key 指纹。任一步失败都会恢复、校验并重新加载旧配置，恢复写
本身失败则明确返回 recovery-required 且保留 root-only 旧配置副本。成功后另开一个禁用密码
回退的 root key-only 会话复核。

保持 `PKUBA_PRODUCTION_AUTOMATION_ARMED=0`，直到 SSH finalizer、真实蓝绿、回切、掉电恢复和
备份恢复演练均通过，且本次生产授权完成。

## 版本化生产工具集

bootstrap 不再把运维脚本作为彼此独立的永久副本安装。固定的 10 个 sbin 工具和 8 个
libexec helper 先从精确 commit 校验 Git blob、Git mode、普通文件属性、Bash/Python 语法与
固定清单，再安装到 root-owned 的
`/usr/local/libexec/pkuba/toolsets/releases/<commit>`。稳定的 `/usr/local/sbin/pkuba-*` 和
`/usr/local/libexec/pkuba/*` 路径只作为指向 `toolsets/current` 的符号链接；forced command、
systemd、手工回切和恢复因此始终解析到同一套工具。版本目录及 `sbin` 仅开放必要的 traverse，
gateway 为 0755，其余 root-only 工具和整个 `libexec` 保持 0700。

部署 gateway 只接受 `verify` 和 `deploy`。两者都经
`/usr/local/sbin/pkuba-sync-release-tools`；部署在同一把全局锁内完成 tag/commit、完整清单和
校验和验证，持久化不可变版本目录，原子切换唯一的 `current` 指针，然后直接执行该版本的
blue/green deploy。同步失败不会建立发布事务、maintenance、writer fence 或接触业务数据。

从旧的平铺 `/usr/local` 工具升级时，不能依赖新标签自举。须先把已通过 PR、required CI 和
独立验收、且已进入 `origin/main` 的精确 commit 建成隔离 worktree；在**创建新标签之前**，
经单独授权的 root maintenance 会话运行一次：

```bash
sudo /usr/bin/bash /verified/path/scripts/prod/sync-release-tools.sh \
  migrate-source 0123456789abcdef0123456789abcdef01234567 /verified/path
```

迁移要求生产 state 无 maintenance、发布或恢复事务，并保持当前应用运行。它先把原 17 个
平铺工具和 sudoers 复制到 root-only `deploy/toolset-migrations`，用这些原字节构建 legacy
兼容工具集，再把全部稳定路径转换为经 `current` 解析的链接。过渡 sudoers 同时允许旧直连和
新 sync；候选 `current`、全部链接及三个 systemd ExecStart 验证完成后，才收紧为仅允许 sync
的 `verify`/`deploy`。任一步失败都会恢复原文件、原 sudoers 和原指针；不会执行部署或修改
数据库、媒体、归档、容器和 worker。成功输出的 commit 与备份目录必须随维护记录保存，随后
才可创建并推送对应稳定标签。

## GitHub 发布

`.github/workflows/release.yml` 是正常发布入口：

1. `vX.Y.Z` 必须指向 `main` 上的已验证提交。
2. 可复用 CI 运行后，复制审核过的 PostgreSQL/Caddy index，并构建 API/Web 不可变镜像。
3. 以正式 HTTPS URL 构建小程序 artifact，保留 30 天。
4. 仅当仓库变量 `PRODUCTION_DEPLOYMENTS_ENABLED=true` 时，经 `production` Environment 读取凭据。
5. 当前 Environment 没有人工审批；推送 Tag 即授权工作流经受限 SSH forced command 自动部署，
   成功后才创建 GitHub Release。

手工 `.github/workflows/deploy.yml` 只可重新部署已存在的不可变 tag，要求输入 `DEPLOY`，
不会重建镜像。GitHub 和服务器均串行化部署。Environment secrets 只包括：

- `PROD_SSH_HOST`、`PROD_SSH_PORT`、`PROD_SSH_USER`；
- `PROD_SSH_PRIVATE_KEY`；
- 经核对的 `PROD_SSH_KNOWN_HOSTS`。

服务器 forced command 只接受无副作用的 `verify 64_HEX_NONCE`，或
`deploy TAG COMMIT API_DIGEST WEB_DIGEST`；其 key 使用 `restrict`，禁止 PTY、转发和任意
shell。密码登录只有在外部探针通过且 root-only finalizer 成功后才关闭。

## 发布事务

每次部署按以下顺序执行：

1. 在全局部署锁内校验并原子切换完整版本化生产工具集；失败时不进入业务事务。
2. 核对 tag、commit、镜像 revision、release contract、Compose、磁盘和业务空闲状态。
3. 写 root-only 持久 transaction journal，持久化 maintenance。
4. 停止并确认 blue/green 两套 API、expiry、scoresheet、archive、outbox 全部 writer 为零。
5. 在同一 writer fence 内生成数据库、媒体、归档配对恢复点；校验语义、哈希和身份，
   `fsync` 每个 payload 与目录，最后写 `SUCCESS`。
6. 对候选执行迁移、复合外键检查、`audit_season_integrity`、`check --deploy` 和 readiness。
7. 直接端口和稳定 Caddy 入口均核对 API/Web tag、commit、worker 心跳和稳定窗口。
8. 原子提交 current、retained、deadline、upstream、release audit；确认完成审计 durable 后才
   移除 maintenance。

网关配置随发布版本生效：部署预检先校验目标 `Caddyfile.gateway`；切流时在维护窗口内
通过 Compose 更新网关的版本目录挂载，等待健康后重载配置，不再只重载旧容器中的文件。
挂载变化会短暂重建网关，但保留 Caddy 证书和配置卷。应用回切、发布中断恢复和成对数据
恢复同样选用目标版本的网关配置；失败时保留维护状态和恢复日志，不将未完成切换记为成功。
新增域名还须满足 DNS 与证书签发条件。提交新发布状态前，部署脚本使用系统信任根验证根域名
与 `www` 的公网 HTTPS、精确 301 和保留路径/查询的目标；不跳过证书校验，不跟随重定向。
配置健康不代表首次 ACME 证书已经就绪；部署探针的 readiness 与两个跳转请求共用最多
120 秒墙钟预算，在预算内重试连接或 TLS 错误。错误的状态码、跳转目标或能力标记仍拒绝，
不会因等待而放宽合同；日常 `--if-advertised` 巡检保持原有短重试策略。
失败进入既有 OLD 恢复方向，不输出部署成功。

事务阶段：

```text
PREPARED → RUNTIME_SWITCHED → STATE_COMMITTING → NEW_COMMITTED
     └───────── 中断时恢复 OLD ─────────┘       └─ 完成 NEW
```

只有持久写入 `NEW_COMMITTED` 后才完成候选；更早阶段一律恢复旧应用。部署、应用回切、恢复
脚本和 systemd 开机服务都先检测未完成 journal，先 durable maintenance，再 fence 全部 writer。
解析、路径、恢复写、Caddy reload、稳定入口或审计任一步失败均保留 maintenance、journal 和
`RECOVERY_REQUIRED`，不得吞掉错误或写成功审计。

## 日常与发布恢复点

北京时间每周二、四 04:15 执行 `pkuba-backup@daily`，保留最近 2 份。
每周日 04:15 执行 `pkuba-backup@weekly`，保留最近 1 份。两类任务各自启用
`Persistent=true`。计划最长间隔为 72 小时，须监控实际最近成功时间。

定时任务在维护和写入围栏内保存数据库和原始媒体，排除下载暂存卷。清单和内容
完成校验并落盘后写入 `SUCCESS`。正常恢复应用后再以低优先级校验和轮换同类恢复点。
缺少成功标记的目录不计数，校验异常时停止轮换，不重新中断服务。
具体格式与下载状态见[定时备份与恢复](BACKUP_AND_ARCHIVE.md#定时备份与恢复)。

新装由 `bootstrap-server.sh` 写入定时器。已有主机不会随应用发布自动改写定时器。
经维护授权，在部署锁内确认没有进行中的事务或备份，核对当前与目标版本的工具差异。
仅当工具集的实际变化限于定时备份脚本时，才可单独用 `sync-release-tools.sh activate-source`
启用已验收并合入 main 的精确版本。保留旧工具版本和定时器配置，逐项核对安装结果。
按新配置更新两个 timer 的 `OnCalendar`，执行 `systemctl daemon-reload` 并仅重启这两个
timer。核对上次和下次触发时间，避免补跑。后续部署切换工具集时须复核定时备份策略，
尤其是重跑旧标签时。不得重跑整机引导或为释放空间提前手工删备份。

发布流程另保留最近 3 个完整配对恢复点，以及每份 FROM/TO 身份所需的 release worktree。
日常/周备份不会挤占这 3 份发布回滚点；失败或缺少 `SUCCESS` 的目录不计可恢复点。
这些本机恢复点仍不能替代异地主机/对象存储备份。

### 本机应用镜像保留

仅在发布成功、退出维护且恢复点校验和轮换成功后，部署脚本才在同一部署锁内清理
本机缓存。保留当前和回滚版本、所有已保留恢复点的 FROM / TO 版本、未完成恢复点中
已记录的镜像摘要，以及运行中和已停止容器引用的镜像。连续三次正常发布通常涉及
四个版本。以实际引用为准，不按固定数量或日期删除。

只处理本仓库按摘要拉取、具有正式版本和提交标识、早于当前版本的 API 和后台镜像。
跳过附加标签、多重引用、来源不明和其他服务镜像。按精确摘要逐一移除，不强制删除，
不清理卷、基础镜像、备份或 GitHub 上的镜像。失败发布不执行该步骤。清单读取失败时
停止清理，移除失败时保留剩余候选，记录告警，已完成的发布保持在线。

## 应用回切与数据恢复

普通应用故障只允许回切保留窗内、release contract 明确兼容的旧应用。保留窗默认 2 小时，实际期限以权威 retained state 中的 deadline 为准：

```bash
sudo /usr/local/sbin/pkuba-rollback-retained-application blue ROLLBACK_APPLICATION_ONLY
```

目标 slot 必须来自权威 retained state。回切验证 tag、commit、worktree、镜像 revision、期限、
capability 和稳定入口，并明确记录 `database_restored=0`、`media_restored=0`、
`archive_restored=0`。没有兼容回切点时保持维护并发布 bridge/hotfix。

只有确认数据库、媒体或归档损坏时，核心开发者才可执行：

```bash
sudo /usr/local/sbin/pkuba-restore-paired-data \
  /opt/pkuba/production/deploy/backups/BACKUP_DIR RESTORE_PAIRED_DATA
```

首次恢复在全局锁内先完成规范路径、固定 manifest allowlist、所有 SHA、release/image identity、
`pg_restore --list`、两份 tar 安全 listing 和 scratch 解包验证；全部通过前不创建 journal、
不维护、不停服、不接触数据。已有 journal/开机重入则先 maintenance 和 writer fence，再复核对象。

配对恢复阶段：

```text
PREPARED → INCIDENT_CAPTURED → DATA_RESTORED → RUNTIME_RESTORED
         → COMMITTED → completed payload/audit → cleanup
```

数据、目标应用和稳定入口通过后，完成 payload 先在事务内持久化，再原子归档并幂等安装审计；
确认审计 durable 后才能移除 marker/maintenance。恢复中再次掉电可重放同一备份。任何写、
reload、probe 或 cleanup 失败都保持零 writer 和可诊断事务。

## 协会公邮切换（0053）

- 切换前核对队列，暂停邮件投递并确认没有在途发送。两小时回切期内两槽均保持
  `PKUBA_ENABLE_EMAIL_PROFILE=0`，检查启动、恢复和回切所用配置，以及两槽实际运行的
  worker。暂停期间 `PKUBA_REQUIRED_WORKERS` 仅移除 `outbox`，其余必需项不变。
- 0053 允许两个协会地址共存，历史邮件保留原收件人。业务仍可入队。旧 worker 不区分新旧地址，
  在回切期间也不得启动。回切只切应用，保留 0053，已有新地址记录时不要反向迁移。
- 确认回切窗口已结束、旧版退出后，按生产配置示例使用 `smtp.126.com` 的 SSL 465 端口，
  超时 15 秒，关闭 STARTTLS。仅在服务器私有环境中设置授权码。核对发件人与登录账号为
  `pkubaoutward@126.com`。取得生产邮件授权后启用新版 worker，恢复 `outbox` 心跳检查，
  核查 readiness、投递结果和失败告警。未完成的旧地址邮件不补发、不标记为成功。

## Readiness 与公开探针

- `/api/v1/health/live`：仅进程存活。
- `/api/v1/health/ready` 与 `/api/v1/health`：数据库、迁移、媒体、归档，以及
  scoresheet/archive/expiry worker heartbeat；任一关键项失败为 503，并返回 tag/commit。
- `https://admin.pkuba.cn/_deployment/ready`：管理站镜像身份。
- 新网关在该响应添加 `X-PKUBA-Gateway-Redirects: root,www`，标记当前部署配置支持的跳转。
  部署必须检查该标记及两个入口；定时探针仅在实际网关返回标记时自动启用跳转检查。
  旧版本缺少标记时只跳过这项新增检查，原 API/后台检查不变；未知标记、网络或证书错误均失败。
  因此仅合并代码不会提前要求旧生产网关提供 `www`，回切旧配置也按旧版本边界检查。
- `production-probe.yml` 每 6 小时定时触发一次，也支持手动触发。仅当仓库变量
  `PRODUCTION_PROBES_ENABLED=true` 时才校验 URL 并执行公开探针。跳过探针不能证明生产环境健康。
- 管理站登录页和登录后侧栏共用统一备案页脚；公开页面验收必须确认工信部备案链接与带
  官方图标的公安备案查询链接均可见、指向 HTTPS 官方页面，并在窄屏和紧凑侧栏中完整换行。

维护期间除健康和部署探针外均返回正式 503、`Retry-After: 120` 和
`Cache-Control: no-store`。每次生产操作后还要核对 HTTPS/HSTS、公开 API、管理站、真实微信
及业务关键写路径。

## 运维查看与禁止事项

```bash
cat /opt/pkuba/production/deploy/state/current.env
ls -lt /opt/pkuba/production/backups/daily
ls -lt /opt/pkuba/production/backups/weekly
ls -lt /opt/pkuba/production/deploy/backups
ls -lt /opt/pkuba/production/deploy/logs
```

- 不得手工删除 transaction、completed、maintenance 或恢复 marker。
- 不得使用 `docker compose down -v`、全局 prune、可变镜像 tag 或未经核对的备份路径。
- 不得只恢复数据库、媒体或归档中的一部分。
- `scripts/deploy-wsl.ps1` 只用于本地，不能复用于服务器。
- GitHub CI 绿、readiness 绿或本地 QA 都不能替代生产授权、真实蓝绿演练和微信发布。


### 记录表规则的兼容发布

先发布携带 `0051_season_scoresheet_rules` 的兼容版本。旧赛季与此阶段的新赛季默认 2024，兼容版本的应用和 worker 均能读取两套规则。确认生产活动槽的能力为 `period-fiba-scoresheet-v1` 后，功能版本才可执行 `0052_activate_scoresheet_rules`。它只切换新赛季默认值，历史记录不回填。

`0052` 前不启用新增的取消资格及球员兼教练校验，禁止写入旧应用无法读取的教练第 3 个附加格。复核和发布请求的幂等指纹不包含客户端规则能力，升级后可用原键重试原请求。

功能版本要求上一槽具备同一能力。回切兼容应用时保留已经执行的迁移，兼容 worker 按数据库中的启用记录和文档自身的规则处理重试。旧界面遇到无法表达的记号只能查看。后续编辑需要支持该规则的客户端。
