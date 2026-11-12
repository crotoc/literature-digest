# app/worker —— 这个项目唯一的后台进程

2026-10-24 建立。在它之前，**这个项目里的一切都在请求里同步跑完**（§10.2），
而那条约定同时写着它自己的出路：

> 排队会让按钮点了什么都不发生，因为没有任何东西会把 job 推下去。真要异步，
> 前提是先有 worker，**不是在页面层起线程**。

这里就是那个 worker，而它是**一个独立进程**（`python -m app.worker`，由 systemd
看着），不是 web 进程里的一个线程。

## 三个文件各管什么

| 文件 | 管什么 |
|---|---|
| `registry.py` | **worker 能跑什么**——`_TABLE` 是这个问题唯一的住处 |
| `loop.py` | 循环节奏、抢占后的收尾、超时、优雅停止 |
| `__main__.py` | systemd 的入口（配日志 + 装信号处理 + 进循环） |

## 加一个 kind 要做的三件事

1. 那个 feature 里拆出「排队」和「跑」两个函数（样板见
   `features/ai_enrichment.enqueue_bulk_review` / `run_bulk_review_job`）；
2. 把它的转移表从那个 feature 的 contract 里**导出**（不要在这边手抄）；
3. 在 `registry.py` 的 `_TABLE` 里加一行。

★ **第 3 步漏了的症状是"任务一直停在 queued、什么都不发生"**——正是上面那句原话
描述的那个病。`claim_next_job` 只问自己登记过的 kind，没登记的它压根不去抢。

## 排队和跑的分界：什么留在请求里

**配置校验留在请求里，慢的那部分交给 worker。**

`enqueue_bulk_review` 在建 job 之前就解析 AI 连接、检查点评模板。理由：用户必须
**当场**知道"你还没配 AI 连接""你一个模板都没勾中"——这些都是他点之前就能改掉的
东西。排进队列再在十分钟后失败的话，他看到的是一个莫名其妙失败的任务。

（这也是「一个配置错误不该制造出一整批内容相同的失败子 job」那条的延续。）

## ★★ handler 必须守的两条

### 1. 进长 I/O 之前先 commit（§12.2）

worker 把活交给 handler 之前已经 commit 过一次了。但 handler 自己写几行再去联网
的话，那段网络时间就又攥着写锁——而 **web 进程和它共用一个 SQLite**，表现出来是
用户点任何要写库的东西都转圈。WAL 只能让"读不被写挡住"，**写和写还是要排队**。

`run_bulk_review_job` 的做法：每跑完一项 `db.commit()` 一次。顺带还让 `counts`
的进度边跑边可见，而不是跑完才一次性出现。

### 2. 终态自己收

handler 算得出"5 篇里 3 篇失败"，worker 算不出（它只知道"handler 没抛异常"）。
所以 handler 自己把 job 推到 `succeeded`/`failed` 并写一个具体的 `reason`。
worker 看到 job 已经是终态就不会去盖它（`loop._finish`）；handler **没**收尾就
落到 worker 的兜底（返回了 = `succeeded`，抛了 = `failed/worker_error`）。

## 已知的边界（都是刻意的，别当 bug）

| 事 | 现在怎样 | 为什么没做 / 怎么治 |
|---|---|---|
| **一次只跑一条 job** | 单线程、顺序 | 一条 30 分钟的批量会把定时那一步也拖后 30 分钟。并发要先解决"多个 worker 共用一个 SQLite 的写锁"，不是加个线程池就完事 |
| **租约 65 分钟** | `LEASE_SECONDS = 3900` | 它必须宽过最慢的 handler（3600），否则正常但慢的 job 会被自己这个进程扫成 `worker_lost`。代价是 worker 真崩了的话那条 job 最多顶 65 分钟显示"正在处理"。正道是**续租**（handler 每项说一句"我还活着"），那要给 handler 的调用约定加一个心跳参数——没做，记着 |
| **没有自动重试** | 租约过期 = `failed/worker_lost` | 退回 `queued` 会和 `retry_job()` 的哲学矛盾，而且"这个 handler 重跑安不安全"是按 kind 才知道的事。重试走已有的 `retry_job()`（它会带上 payload） |
| **超时不是万能的** | `SIGALRM`，只在主线程 | 卡在不响应信号的 C 调用里的 handler 叫不醒，那种只能靠 systemd 重启 + 下一轮扫租约。这正是 `leased_until` 存在的理由 |
| **轮询，不是推送** | 2 秒一轮 | 没活干的时候 2 秒打一次库。要做成推送得引入一个消息中间件，而这个项目连 Redis 都没有 |

## 怎么装 / 怎么看它在干什么

unit 文件在仓库里：**`deploy/literature-digest-worker.service`**。
`/etc/systemd/system/` 下那一份是**拷贝**——改了仓库里这一份要重新 `cp` + `daemon-reload`，
不要只改线上那一份（那样下次重装就退回旧的了，而且 git 里看不出线上在用什么）。

```bash
cp deploy/literature-digest-worker.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now literature-digest-worker
```

★ **unit 里不传任何命令行参数**，参数（租约、每轮上限、空转间隔）只在 `loop.py` 里有
一份。这样"线上到底在用什么参数"只有一个答案。

★ **停的时候不等正在跑的 handler**（`TimeoutStopSec=30`，而一次批量点评上限 3600 秒）。
被打断的 job 还握着租约，下一轮 `expire_lost_jobs` 把它标成 `failed/worker_lost`，
用户在卡片上看得见、可以重跑；每篇都单独 commit，所以最多丢被打断那一篇。
等 3600 秒换来的只是省掉这一次重跑，而代价是每次部署都可能卡一小时。

```bash
systemctl status literature-digest-worker
journalctl -u literature-digest-worker -f          # 实时
journalctl -u literature-digest-worker --since -1h # 最近一小时
```

日志里一条 job 的完整一生长这样：

```
接手 job 612（ai_enrichment_bulk_assess）
job 612（ai_enrichment_bulk_assess）跑完了，用了 41.3 秒
```

出问题时要看的两条：

- `有 N 条 job 的租约过期了，标成 worker_lost：[(612, 'ai_...', 'host:1234')]`
  —— 那个 `worker_id` 就是**上一个**跑它的进程。§12.3 记过一次真实事故
  （`pkill` 没杀干净、两个进程跑同一个 SQLite），这一列就是为了那种时候看得出来。
- `这一轮炸了，歇一会儿再来` —— 循环本身出错（不是某条 job）。循环**绝不会**被
  一次异常带死，因为那样表现出来是"队列不动了"而 systemd 看到进程还活着、不会
  重启它——最难查的那种故障。

## 分层上的位置

`registry.py` 的表在 `app/` 而不在 `domain/jobs`：`domain/jobs` 刻意不认识任何
具体 kind（它的模块 docstring 第一句就是这件事），"哪个 kind 交给哪个函数跑"是
**装配层的知识**——和 `app/shell/registry.py` 决定"哪些页面挂进这个应用"同一层。

反过来，`claim_next_job` / `expire_lost_jobs` 留在 `domain/jobs`，判据是
**不变式归谁**："两个 worker 不可能抢到同一行"只有拥有这张表的 SQL 的那一层能
保证，而 `app/` 按架构约定不写 SQL。完整的分界表在 `domain/jobs/README.md`。

★ `scripts/lint.sh` 规则 7 的依赖方搜索**已经带上 `app/worker/`**（2026-10-24
加的，理由和当年加 `app/api/` 一样，见 §24.2①a）。它是**第三个客户端**：
`app/pages`（人）、`app/api`（浏览器扩展）、`app/worker`（后台）。
