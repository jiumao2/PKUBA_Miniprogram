# API 写入幂等与列表分页

## 写入幂等

下列高风险命令接受可选请求头 `Idempotency-Key`：

- `POST /api/v1/reschedule-requests/`
- `POST /api/v1/scoresheets/{scoresheet_id}/publish`
- `POST /api/v1/admin/schedule-imports/{batch_id}/confirm`
- `PUT /api/v1/admin/seasons/{season_id}/draw-assignments`
- `POST /api/v1/admin/seasons/{season_id}/lifecycle/apply`
- `POST /api/v1/game-media/games/{game_id}`
- `POST /api/v1/admin/game-media/games/{game_id}`
- `POST /api/v1/admin/seasons/{season_id}/exports`
- `POST /api/v1/admin/system-backups`
- `POST /api/v1/admin/archive-jobs/{job_id}/confirm-saved`
- `POST /api/v1/admin/archive-jobs/{job_id}/discard`
- `POST /api/v1/admin/seasons/{season_id}/media-purge/apply`
- `POST /api/v1/admin/media-purge-jobs/{job_id}/retry`

上述归档命令沿用既有服务端幂等机制；OpenAPI 将该可选请求头显式列出，生成客户端可按同一合同重放，不另建归档幂等流程。

键必须为 1–200 个非空字符。同一账号、业务命令和键在 24 小时内：

- 请求内容相同时返回第一次成功提交的相同 HTTP 状态和业务结果，不重复执行写入。
- 请求内容不同时返回 `409 IDEMPOTENCY_KEY_REUSED`。
- 业务本身失败时不保存结果，调用方修正请求后可重试。

服务端只保存键和规范化请求的 SHA-256 摘要，不保存原始键。第一次业务写入、响应快照和幂等记录位于同一 PostgreSQL 事务，并使用事务级 advisory lock 串行处理并发重试。涉及临时签名 URL 的接口只保存稳定资源 ID，重放时重新生成当前可用的签名地址。

TypeScript 客户端默认为每次新命令生成键，也允许调用方显式传入既有键。网络超时后必须用同一个键重试；用户主动发起另一项业务时应生成新键。

## 列表分页

以下列表统一返回：

```json
{
  "items": [],
  "total": 0,
  "page": 1,
  "page_size": 100
}
```

已分页接口：

- `GET /api/v1/public/games`
- `GET /api/v1/reschedule-requests/`
- `GET /api/v1/scoresheets/`
- `GET /api/v1/admin/game-media/`

`page` 最小为 1，`page_size` 限制在 1–100。现有页面为保持交互不变，会由共享客户端按 100 条逐页读取并设置 1000 页安全上限；新增大数据页面应优先直接展示服务端分页，不应重新实现整表接口。

小程序“对阵”的赛程赛果使用专用比赛日游标接口 `GET /api/v1/public/schedule-days`，不自动收集上述通用比赛分页：

- `direction=initial` 在当前赛季默认定位北京时间今天，在历史赛季默认定位最后一个有效比赛日。
  响应中的 `archived` 控制是否隐藏“回到今天”。初次最多返回含焦点日的 5 个日期。可选
  `anchor_date=YYYY-MM-DD` 时，改为定位公开、非 `VOID` 比赛中距离锚点最近的比赛日，距离相同
  优先未来比赛日，并在 `focus_date` 返回最终定位日期。该参数对其他方向不生效。
- `direction=before|after` 使用首/末已加载比赛日作为日期游标，每次最多追加 5 个比赛日。
- `direction=range` 只重新核对客户端已加载日期范围，范围最多 180 天，不主动扩展窗口。
- 日期游标页以比赛日为单位，因此不会截断同一天，也不会出现页码。

## 首页与赛季切换

`GET /api/v1/public/home` 在同一响应返回标题信息 `season` 和按展示顺序排列的 `honors`。
公开赛季的[名次](USER_GUIDE.md#42-赛季名次)尚未确定时，`honors` 为空数组。
新版小程序只在旧服务端缺少 `season` 时另取 `/api/v1/public/season`，丢弃旧请求的迟到响应。

`GET /api/v1/public/seasons` 按页返回可浏览赛季的 ID、年份、名称和状态。当前公开赛季排在
最前面，往届按归档操作时间倒序排列，没有归档记录的旧数据随后按赛季结束日期倒序排列。
默认浏览第一项，名次不完整时仍可查看已公布的比赛。准备中赛季不可选。

首页、比赛列表、比赛日、排名、淘汰赛和公开统计支持 `season_id`。切换后分页与筛选均携带
同一赛季 ID，旧请求不再更新页面。显式指定不可见或不存在的赛季返回 `404 NO_PUBLIC_SEASON`。
单场详情和按比赛 ID 查询的统计以该比赛所属赛季为准，不改变当前选择。

数据页通过 `GET /api/v1/public/season?browse=true` 获取默认浏览赛季的组别，也可指定
`season_id`。不带参数的 `GET /api/v1/public/season` 仍只返回当前公开赛季，休赛期返回
`404 NO_PUBLIC_SEASON`，避免将历史赛季用于身份、认领或管理操作。

## 变更要求

- 新增会创建不可重复业务结果的命令时，必须评估是否纳入幂等保护。
- 幂等命令不得绕过既有领域服务、版本检查、权限检查、事务或审计。
- 新增可能随赛季增长的集合接口时，必须使用同一分页结构并覆盖过滤条件、页边界和空页测试。
- OpenAPI 变更后运行 `npm run generate:api`，并由全仓检查确认生成客户端没有过期。
