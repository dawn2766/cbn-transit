# 排障手册

按层排查，**在第一个失败的层停下**。部署步骤见 [README](../README.md)，
部署前的判断项、密钥隔离与轮换见 [DEPLOYMENT](DEPLOYMENT.md)。

## 先分清是「一个账号坏了」还是「整个中转坏了」

多账号下这是第一个要回答的问题，它决定去查哪一层：

```bash
D=https://<域名>; A=<A 账号 Key>; B=<B 账号 Key>
for k in "$A" "$B"; do
  printf '%s: ' "$(echo "$k" | cut -c1-8)"
  curl -s -o /dev/null -w '%{http_code}\n' "$D/v1/models" -H "Authorization: Bearer $k"
done
curl -s -o /dev/null -w 'unknown-key: %{http_code}\n' "$D/v1/models" -H 'Authorization: Bearer nope'
```

| 结果 | 结论 | 去查 |
|---|---|---|
| 全部 Key `401` | 中继读不到注册表，或注册表损坏 | 「注册表」一节 |
| 某个 Key `401`，其它 `200` | 该 Key 不在注册表，或与工作区不一致 | 「单账号 401」一节 |
| 某个 Key `502/503`，其它 `200` | 只有该账号的工作区不可用 | 「单账号不可用」一节 |
| 全部 `502/503` | 中继进程或 nginx 挂了 | 「整层」一节 |

## 谁在探谁

四套健康探测各自用途不同，看到"健康"要先确认是哪一套说的：

| 探测者 | 探什么 | 超时 | 判定 |
|---|---|---|---|
| `cnb-register.py` | 该账号候选工作区 `https://<bid>-<port>.cnb.run/health` | 5s | 200 + JSON `status=="ok"`，不跟随跳转 |
| `cnb-ai-watchdog.sh` | 固定域名（一次）+ 每个账号已注册的 upstream | 8–10s | 200 + JSON `status=="ok"` |
| `imgsanitize.py` | 每个账号当前的 upstream `/health` | 2s | 200 + `status=="ok"`，顺带记 `max_body_bytes` |
| 你的 curl | `https://<域名>/healthz`（中继自身） | — | HTTP 200 |

## 体检

```bash
D=https://<域名>; K=<某个账号的 Key>

curl -sS -o /dev/null -w 'relay=%{http_code}\n' "$D/healthz"   # 中继进程活着
curl -sS "$D/v1/models" -H "Authorization: Bearer $K" | head -c 300
```

服务器侧：

```bash
sudo python3 /usr/local/bin/cnb_accounts.py --path /etc/cnb-ai/config/accounts.json list
sudo journalctl -u cnb-register -n 20 --no-pager    # 注册流水（含 account=）
sudo journalctl -u cnb-imgsanitize -n 20 --no-pager # 中继流水（accounts loaded / 未知 key）
tail -n 20 /var/log/cnb-ai-watchdog.log             # 逐账号自愈流水
sudo systemctl is-active nginx cnb-register cnb-imgsanitize
```

## 注册表

`/etc/cnb-ai/config/accounts.json` 是唯一事实源；中继按 mtime 热加载。

| 检查 | 命令 / 期望 |
|---|---|
| 文件存在且 root 600 | `sudo ls -l /etc/cnb-ai/config/accounts.json` |
| 结构合法 | `sudo python3 /usr/local/bin/cnb_accounts.py --path ... list` 无报错 |
| 每个账号有 upstream | 上面的 `list` 里 `upstream=` 不是 `-` |
| 中继已加载 | `journalctl -u cnb-imgsanitize` 有 `accounts loaded: N account(s): ...` |
| 中继拒绝加载 | 有 `accounts unusable: <原因>` → 按原因改，改完自动重读 |

常见原因：文件是 `0644`（install 会改 600）、手工编辑时 JSON 语法错、
`upstream` 写成完整 URL（只能是 `<bid>-<port>.cnb.run`）、两个账号共用同一个 `reg_token`。

## 整层：所有 Key 都不通

| 检查 | 命令 |
|---|---|
| nginx 状态 | `systemctl is-active nginx` |
| 配置合法性 | `nginx -t` |
| 中继状态 | `systemctl is-active cnb-imgsanitize cnb-register` |
| 中继自检 | `curl -s http://127.0.0.1:9004/healthz` |
| 证书有效期 | `openssl s_client -connect <域名>:443 -servername <域名> </dev/null \| openssl x509 -noout -dates` |
| DNS | `dig +short <域名>` |
| 端口监听 | `ss -lntp`（看 443 / 9003 / 9004） |

502 且日志 `no resolver defined`：这是**旧版单账号 vhost** 的残留（它用变量 upstream）。
多账号版 vhost 不含 `$cnb_ai_upstream`，按 README 重新渲染 vhost 即可。

## 单账号 401

```bash
# 直接问该账号的工作区，绕开中继，区分是 Key 问题还是链路问题
curl -sS "https://<该账号当前 business_id>-<注册表 port>.cnb.run/v1/models" -H "Authorization: Bearer $K"
```

- 直连 `200`，经域名 `401` → Key 不在注册表（或注册表里是另一个账号的摘要）。
  用 `cnb_accounts.py list` 确认账号在册，再核对 `proxy.yml` 的 `PROXY_KEY`。
  核对方法（只打印摘要，不打印 Key）：

  ```bash
  printf '%s' "$K" | sha256sum        # 应等于 list 里该账号的 key_sha256
  ```

- 直连也 `401` → 工作区自己的 `PROXY_KEY` 与客户端 Key 不一致：改该账号私密仓库后重启工作区。
- 直连 `302` → 该账号的工作区正在回收/已换代；看门狗会在 ≤1 分钟内重新注册当前运行代际。cron 只保证工作区存在，不负责重注册。

## 单账号 502/503

| 现象 | 含义 | 处理 |
|---|---|---|
| `503 upstream_unavailable`，`Retry-After: 10` | 中继层：该账号 `upstream` 为空（还没注册过） | 看该账号的 cron / `journalctl -u cnb-register` |
| `503`，且 workspace/list 显示 `closed` | 该账号工作区没在跑 | 看门狗会 start（10 分钟冷却）；也可页面点「云开发」 |
| `503`，workspace/list 显示 `running` 但直连不健康 | 工作区假死 | 看门狗在 `FAKEDEATH_THRESHOLD` 次失败后停/起该工作区 |
| 该账号 `502`、`journalctl -u cnb-imgsanitize` 有 `upstream unavailable account=<id>` | 中继到工作区的 TLS/TCP 失败 | 先 `dig` 该 `business_id` 子域名；DNS 正常则等重注册 |

**只有出问题的账号会被重启**：看门狗按账号记 `fail_count.<id>` / `last_start.<id>` /
`last_fakedeath.<id>`，其它账号的状态文件不受影响。

## 第 4 层：补全被拒

链路上有**四层不同的请求体上限**，看清是哪一层回的，否则会在错误的层上找问题：

| 层 | 上限 | 超限表现 |
|---|---|---|
| nginx | 无（`client_max_body_size 0`） | — |
| 中继（本仓库） | 共享预算 `CNB_RELAY_BODY_BUFFER_BYTES`（默认 512 MiB）；含图请求另有 **10 MiB 网关线路预算** | JSON `413` + `max_body_bytes`；并发争用 `503 relay_busy` + `Retry-After` |
| 工作区代理 | `PROXY_BODY_BUFFER_BYTES`（默认 1 GiB），单请求容量为其 1/4 | JSON `413` + `max_body_bytes`；`503 server_busy` |
| **CNB AI 网关** | **10 MiB，不可配置** | `413 … limit 10.00MB` |

10 MiB 是**出站**预算：含图片的请求在被中继压到 10 MiB 以内之后才可能成功，
所以"把中继预算调大"对这个 413 没有帮助。

中继不会给装得下的请求增加任何成本：体积不超过「网关预算 − 4 KiB」的 1/5
（约 2.0 MiB，这是由工作区代理的变换边界推出的上界，不是估算值）的请求既不解析
也不做图片预算，直接字节级转发；更大的请求才解析一次并按线路预算决定是否要
压缩/省略图片。因此 `journalctl -u cnb-imgsanitize` 里出现 `image budget` 行，
就意味着这一次请求确实超过了 10 MiB 预算线索——它是排障信号，而不是常态。

| 响应 | 含义 | 处理 |
|---|---|---|
| `400` `11128` | 渠道校验，指纹未被中和 | 确认 vhost 把 `/v1/chat/completions` 指向 `cnb_imgsanitize`；见 [CLIENT-PROMPTS](CLIENT-PROMPTS.md) |
| `400` `11133` | 工具配对不完整 | 中继已尝试修复并重试一次；仍失败说明修复未改变配对，检查客户端历史 |
| `401 invalid api key`（中继层） | Key 不在注册表 | 见「单账号 401」 |
| `413` HTML | 有别的 nginx 层加了 `client_max_body_size`（本仓库 vhost 为 `0`） | 找出并去掉那一层的上限 |
| `413` `remote URL images cannot be resized` | 请求里是远端 URL 图片，中继不能下载/压缩 | 改用内联 base64 附件，或缩短会话历史 |
| `413` `limit 10.00MB` | 网关硬上限 | 减少图片、压缩会话历史 |
| `403` `MODEL_NOT_IN_LIST` | 该模型对**这个账号**不可用 | `/v1/models` 不是权限校验，换模型或确认该账号权限 |
| `503` `relay_busy` | 中继内存或图片处理并发打满（全域名共享） | 降低并发，或调大 `CNB_RELAY_BODY_BUFFER_BYTES` |
| `429` 补全 | 该账号上游限流 | 换账号（换 Key）或等待 |

## 第 5 层：流式异常

```bash
curl -sN https://<域名>/v1/chat/completions -H "Authorization: Bearer $K" \
  -H 'Content-Type: application/json' \
  -d '{"model":"<模型>","messages":[{"role":"user","content":"count to 5"}],"stream":true}' \
  | grep -c '^data: '
```

只有 1 块 → 某处开了缓冲；直接超时 → `proxy_read_timeout` 太小（当前 3600s）。

## 主动验证自愈

见 [DEPLOYMENT §6](DEPLOYMENT.md)：改坏**一个**账号的 upstream，确认它自己恢复、
另一个账号全程 `200`。

## 紧急处置

| 场景 | 动作 |
|---|---|
| 新部署的中继有问题 | `systemctl stop cnb-imgsanitize`；此时所有 Key 都不通，恢复旧版本后 `systemctl start` |
| 怀疑某账号 `PROXY_KEY` 泄露 | 按 DEPLOYMENT §7 **只轮换该账号**，其它账号不受影响 |
| 怀疑某账号 `REG_TOKEN` 泄露 | 给该账号 `--reg-token <新值>` 并重启 `cnb-register`；核对该账号 upstream 是否为自家工作区 |
| 注册表被改坏 | 用 `/root/.cnb/key.<id>` + `put-account` 重建该账号；中继会热加载 |
| 完全重建 | 重新执行 `sudo ./install.sh --domain <域名> --yes`（幂等，注册表保留） |

## 积分池（系统级 Key）

### 先分清是「池没配」还是「池都见底」

```bash
D=https://<域名>; K=<系统级 Key>
sudo python3 /usr/local/bin/cnb_accounts.py --path /etc/cnb-ai/config/accounts.json show-pool
curl -sS "$D/pool/state" -H "Authorization: Bearer $K"
```

| 结果 | 结论 | 去查 |
|---|---|---|
| `pool: not configured` | 注册表没有 `pool` 段 | `put-pool --chain ...` 写入 |
| `curl` `401` | Key 与 `pool.key_sha256` 不一致，或请求没带对 Key | 用 `sha256sum` 核对（只打摘要） |
| `curl` `503 pool-not-configured` | 同上，池未配置 | 同上 |
| `/pool/state` 里 `registered:false` | 该成员还没注册工作区 | 该账号的 cron / 看门狗 |
| 请求 `503` 且日志 `no pool account has a registered workspace` | 整个池都没工作区 | 先修账号级可用性 |
| `show-pool` 的 `active` 是链头，并提示记录的月份已过期 | 月份边界：`epoch` 与当前月份不一致，指针按未设置处理 | 正常，不是丢配置 |

`show-pool` 输出里的 `active` 一行会区分两种情况：`chain head; nothing has failed
over yet`（从未切过号）与 `chain head; the recorded pointer is from <YYYY-MM> and the
month has since changed`（跨月失效）。后者无需处理。

### 切号是预期行为，不是故障

| 日志 | 含义 | 动作 |
|---|---|---|
| `pool switch a -> b (AI credits exhausted)` | 该账号确实见底，已记住 b | 无需处理；额度重置前一直用 b |
| `pool exhausted: all N chain member(s)` | 一轮都见底 | 已返回错误并把指针复位链头；等额度重置 |
| `pool member 'x' has no registered workspace; skipped` | 该成员跳过 | 修那个账号 |
| `pool member 'x' has no readable client key; skipped` | 缺 `/root/.cnb/key.x` | 补文件（600） |
| `pool cursor not written` | `pool-state.json` 目录不可写或替换失败 | 当前进程仍记住新账号，但重启后会回到链头；修复目录权限并重新 `rotate-pool` |

**切号只在「AI credits 用尽」时发生**：`11128`、`11133`、`413`、限流、5xx、传输失败一律不切。
看到「池一直用同一个账号」是正常的，不是卡住。

### 跨月：指针为什么自己回到链头

CNB 的免费额度是 **500 credits/月**，每个自然月边界清零且不结转；平台按北京时间
（UTC+8）划分自然月。池的指针因此带一个月份戳 `epoch`：

```json
{"version": 1, "active": "gamma", "epoch": "2026-11"}
```

`pool-state.json` 的 `epoch` 与当前月份（北京时区 `YYYY-MM`）不一致时，整份状态按
「未设置」处理，请求直接从 `chain[0]` 开始，并在下一次真实切换时重写该文件。
没有 `epoch` 的旧文件按其**修改时间所在月份**解释——所以升级后手工选定的账号不会
在当月被静默挪回链头，而跨月后同样失效。因此每月 1 号之后不需要先失败一次，
最高优先级的账号就会被先重试。

| 现象 | 含义 |
|---|---|
| `/pool/state` 的 `active` 在月初变回链头 | 正常：`epoch` 过期 |
| 手写 `pool-state.json` 后行为不符预期 | 缺 `epoch` 时按文件修改时间判月；用 `rotate-pool` 写，不要手写 |
| `rotate-pool` 之后仍有旧行为 | 检查 `CNB_POOL_STATE_FILE` 指向的文件与 CLI `--state` 是否是同一个 |
| `show-pool` 报 `module 'cnb_pool' has no attribute ...` | 半升级：CLI 与 `/opt/cnb-imgre/cnb_pool.py` 版本不一致。重跑 `install.sh` |

`cnb_pool.py` **只装一份**，在 `/opt/cnb-imgre`。CLI 从那里读，不再依赖 `sys.path`
顺序；`/usr/local/bin` 下若出现同名副本会被 `install.sh` 删除，因为它会抢在正确
模块前面被导入，让所有池子命令读到上一版模块。

### 手动调整

```bash
C="sudo python3 /usr/local/bin/cnb_accounts.py --path /etc/cnb-ai/config/accounts.json"
$C show-pool                                  # 链 + 当前账号 + 指针月份
$C rotate-pool --id beta                      # 立刻改用 beta
$C rotate-pool --next                         # 往前挪一格
$C put-pool --chain primary,beta,gamma        # 改优先级（保留现有系统级 Key）
```

改优先级**不会**静默挪走流量：`put-pool` 只改链，当前账号由 `pool-state.json` 决定；
若该账号已不在链里，下个请求从链头开始。

或走 HTTP（系统级 Key 鉴权，等价）：

```bash
curl -s -X POST $D/pool/state -H "Authorization: Bearer $K" \
  -H 'Content-Type: application/json' -d '{"chain":["primary","beta","gamma"],"active":"primary"}'
```

### 系统级 Key 的轮换

与账号级 Key 一样按「先生成、再写入、后验收」：

```bash
sudo sh -c 'openssl rand -hex 24 | sed "s/^/sk-/" > /root/.cnb/pool.new && chmod 600 /root/.cnb/pool.new'
sudo python3 /usr/local/bin/cnb_accounts.py --path /etc/cnb-ai/config/accounts.json \
  put-pool --key-file /root/.cnb/pool.new
# 验收：新 Key 200 / 旧 Key 401 / 账号级 Key 仍 200
```

中继按注册表 mtime 热加载，**不需要重启**。轮换后记得把客户端与 DSH 里的
`CBN_POOL_API_KEY` 一起换掉。

## 常规体检与证书

证书续期可能被 `certbot --nginx` 改坏 vhost（relay location 被还原），
域名几小时后才失效且没有明显线索。每次续期后复查：

```bash
sudo certbot renew --dry-run
grep -c 'cnb_imgsanitize' /etc/nginx/sites-available/<域名>       # ≥ 2
grep -c '\$cnb_ai_upstream' /etc/nginx/sites-available/<域名>     # = 0
sudo nginx -t && sudo systemctl reload nginx
```

证书到期时间：

```bash
echo | openssl s_client -connect <域名>:443 -servername <域名> 2>/dev/null \
  | openssl x509 -noout -dates
```

## 日志位置

| 路径 | 内容 |
|---|---|
| `/var/log/nginx/access.log` | 状态码（`302`/`503` 增多即上游异常） |
| `/var/log/nginx/error.log` | 握手失败、上游连接错误 |
| `journalctl -u cnb-register` | 每个账号的注册候选与切换结果（带 `account=`） |
| `journalctl -u cnb-imgsanitize` | 注册表加载、未知 Key 拒绝、指纹中和、图片压缩、配对修复重试 |
| `/var/log/cnb-ai-watchdog.log` | 逐账号探活、重注册、受控停机 |
| `/var/lib/cnb-ai-watchdog/` | `fail_count.<id>`、`last_start.<id>`、`last_fakedeath.<id>`、锁 |

中继日志不记录提示词正文，也不记录 Key；只记录账号 id、计数与字节数。
