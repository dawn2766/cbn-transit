# 部署与密钥手册（从中转仓库视角）

安装步骤见 [README](../README.md)，逐层排障见 [OPERATIONS](OPERATIONS.md)。
本文件只记录**部署前要想清楚的判断**、**容易踩且会静默生效的坑**，以及验收动作。

## 1. 开工前先确认的六件事

答案会改变方案，别假设：

1. **有域名 + 一台能对公网开 443 的 VPS 吗？** 两者都没有就没有固定域名，
   只能用会漂移的 `https://<bid>-9001.cnb.run` 并手工改 `baseURL`。
   VPS 的 443 必须对公网可达——工作区要回连 `POST /ops/register`。
2. **要接几个 CNB 账号？** 多账号不是一个账号开几个 Key：**客户端 Key 属于具体账号**
   （它同时是那个账号工作区的 `PROXY_KEY`），账号数 = 工作区数 = 注册表条目数。
   每个账号要各自建组织、仓库、秘钥仓库和工作区。账号之间**额度完全独立**，
   本仓库不做配额合并计数，也不允许一个账号的 Key 借用另一个账号的额度。
   可选的积分池只决定「先花哪个账号的额度」，花掉的仍记在原账号名下。
3. **代码仓库是公开还是私有？** 别凭印象，直接验：

   ```bash
   curl -s -o /dev/null -w '%{http_code}\n' "https://cnb.cool/<org>/<repo>/raw/main/.cnb.yml"
   ```

   不带凭据返回 `200` 就是公开，那么里面出现过的任何值都按已泄露处理。
4. **工作区代理占哪个端口？** 默认 `9001`（`PROXY_PORT`）。它同时出现在
   子域名（`-9001`）和 `CNB_VSCODE_PROXY_URI` 里。改端口要同步三处：
   该账号 `put-account ... --port`、工作区 `PROXY_PORT`、看门狗的默认端口。
   一个域名下**不同账号可以用不同端口**，注册表按账号记。
5. **默认分支叫什么？** `.cnb.yml` 的 keepalive cron 写在 `main:` 键下；
   分支不叫 `main` 就改名键或改分支，否则 cron **静默不触发**。
6. **这台机器/这个域名上还有别的站点吗？** 永远只新增 `server_name` 块，
   不动既有 vhost，最后确认其它站点仍然正常。

## 2. 账号模型与三条不变量

`/etc/cnb-ai/config/accounts.json`（root 600）是唯一事实源：

| 字段 | 谁写 | 谁读 | 含义 |
|---|---|---|---|
| `key_sha256` | `put-account` | 中继 | 客户端 Key 的摘要；明文**从不落盘** |
| `reg_token` | `put-account`（生成）/ 注册服务 | 注册服务 | 该账号的 `X-Reg-Token`，账号间不得复用 |
| `upstream` | 注册服务 | 中继 | 当前 `<bid>-<port>.cnb.run`，未注册为空 |
| `port` | 注册服务 / `--port` | 中继、看门狗 | 工作区代理端口 |
| `repo` | `put-account` | 看门狗、`/pool/state` | 该账号的 `org/repo`（组织名供 `/pool/state` 展示） |
| `cnb_token` | `put-account` | 看门狗 | 该账号的 CNB 个人令牌 |

三条不变量（测试里逐条钉住，[tests/test_accounts.py](../tests/test_accounts.py)）：

1. **Key 只选一个账号**，未注册的 Key 在中继层 401，不落到任何工作区；
2. **前转的是客户端自己的 Key**，中继不替换凭据，工作区仍是最终裁判；
3. **一个账号的重注册只能推动自己的上游**，`reg_token` 账号间唯一。

> 因此 `proxy.yml` 里的 `PROXY_KEY` 与注册表里该账号的 Key 摘要**必须是同一把 Key**。
> 写错了的表现是：该 Key 在中继层就 401，或工作区回 401 `invalid api key`。

积分池在此之上再加一条：`pool.key_sha256` **不能与任何账号的 `key_sha256` 相同**
（`set_pool` 会拒绝），否则同一个 Key 会有两种路由含义。

## 3. 密钥隔离（最容易出事的一步）

`.cnb.yml` 里 **`env:` 会静默覆盖 `imports:`**。凭据同时出现在两处时，
流水线看起来一切正常，而明文已经进了 git 历史。所以**每个账号**都要：

| 仓库 | 可见性 | 放什么 | 允许放密钥 |
|---|---|---|---|
| `<org>/cnb2dsh` | 公开或私有 | `.cnb.yml`（只有 `imports:`） | **绝不** |
| `<org>/cnb2dsh-secrets` | **私有** | `proxy.yml` | 是，这就是它的用途 |

私有仓库的 `proxy.yml`：

```yaml
PROXY_KEY: "sk-<该账号的客户端 Key>"
REG_TOKEN: "<该账号的 REG_TOKEN，与注册表一致>"
REGISTER_URL: "https://<域名>/ops/register"
```

再把导入范围收紧到 `allow_slugs: <org>/cnb2dsh`，否则任何仓库都能拉走这些值。

推送前两处都要查（工作区 **和历史**）：

```bash
git grep -nE 'sk-[0-9a-f]{16,}|REG_TOKEN:\s*\S' -- . || echo clean
git log -p -- .cnb.yml | grep -E 'sk-[0-9a-f]{16,}' && echo "历史已泄露 → 直接轮换"
```

历史泄露时**轮换**，不要花力气洗历史：轮换很便宜，判断“有没有被抓走”很贵。

## 4. 证书续期会静默毁掉中转

**这个坑踩过一次。** `certbot --nginx` 续期时可能重写 vhost，把 relay location
或整段 `location /` 打回原形；域名几小时后才失效，而且当时没有明显线索。

vhost 定稿之后必须跑一次：

```bash
certbot renew --dry-run
grep -c 'cnb_imgsanitize' /etc/nginx/sites-available/<域名>   # ≥ 2（location / 与 upstream 块）
grep -c '\$cnb_ai_upstream' /etc/nginx/sites-available/<域名> # = 0（多账号版不再用上游变量）
nginx -t && systemctl reload nginx
```

之后每次续期都复查这三项。

## 5. 把工作区接到中转端

`.cnb.yml` 两个阶段都要 `imports:`，`env:` 里只放非密钥值
（`REGISTER_URL` 也可以来自私密文件，它不是密钥）：

```yaml
$:
  vscode:
    - docker:
        image: cnbcool/default-dev-env:latest
      imports:
        - https://cnb.cool/<org>/cnb2dsh-secrets/-/blob/main/proxy.yml
      env:
        REGISTER_URL: https://<域名>/ops/register
      services:
        - name: vscode
          options:
            keepAliveTimeout: 18h     # 不设会被约 10 分钟回收一次
        - docker
      stages:
        - name: start-ai-proxy
          script: |
            bash "$(pwd)/deploy/start.sh"

main:
  "crontab: */5 * * * *":
    - name: keepalive
      # …同一份 imports:；非破坏性：无运行工作区才 start，有则重注册，绝不 stop
```

`deploy/start.sh` 注册失败**非致命**，cron 是兜底。不要改成 `exit 1`：
中转端抖一下就会让每次工作区启动变红。

## 6. 验收：双账号 + 主动打断自愈

设计说明不算证据，部署当天手动破一次。

**双账号路由**（把 `A` / `B` 换成两个账号的 Key）：

```bash
for k in "$A" "$B"; do
  printf 'models: '
  curl -s -o /dev/null -w '%{http_code}\n' https://<域名>/v1/models -H "Authorization: Bearer $k"
done
curl -s -o /dev/null -w 'unknown key: %{http_code}\n' https://<域名>/v1/models \
  -H 'Authorization: Bearer definitely-not-a-key'        # 期望 401
BASE_URL=https://<域名> PROXY_KEY=$A OTHER_KEY=$B ./smoke-test.sh
```

两个 Key 都要 `200`；然后**只对 A 做一次重注册**，B 的 `upstream` 必须不变：

```bash
sudo python3 /usr/local/bin/cnb_accounts.py --path /etc/cnb-ai/config/accounts.json list
```

**打断自愈**：把某个账号的 upstream 改坏，再确认它自己恢复且另一个账号全程正常。

```bash
sudo cp /etc/cnb-ai/config/accounts.json /tmp/accounts.bak
sudo python3 - <<'PY'
import json
p = '/etc/cnb-ai/config/accounts.json'
d = json.load(open(p))
# 把 upstream 改成一个格式合法（[a-z0-9]+-[0-9]+.cnb.run）但不存在的子域名：
# 注册表会校验这个形状，所以 <bid> 要换成编造的 id（绝不要填真实工作区）。
d['accounts']['primary']['upstream'] = '<bid>-9001.cnb.run'
json.dump(d, open(p, 'w'), indent=2)
PY
watch -n 15 "curl -s -o /dev/null -w '%{http_code}\n' https://<域名>/v1/models -H 'Authorization: Bearer $A'"
```

应当在下一次 cron（≤5 分钟）或看门狗（≤1 分钟）内恢复 `200`，并能在
`journalctl -u cnb-register` 与 `/var/log/cnb-ai-watchdog.log` 看到对应流水。
恢复后用 `/tmp/accounts.bak` 覆盖回去（或让它自己重新注册）。

2026-11-04 的历史观测：cron 路径约 82 秒恢复。这是当时单账号的结果，不是对当前
多账号控制器的时长承诺。

**积分池验收**：写入系统级 Key 后，先确认请求落在链头账号（`show-pool` 的
`active` 一行），再让链头返回一次「AI credits 用尽」，确认 `pool switch` 日志
出现、`pool-state.json` 的 `active` 与 `epoch` 都更新，且账号级 Key 仍然各自
`200`。注意判据只认额度用尽，其它拒绝不会切号。若日志出现 `pool cursor not written`，说明状态目录不可写：当前进程仍会记住新账号，但重启后回到链头，应按部署故障修复目录权限。

## 7. 密钥轮换顺序（按账号）

顺序错了会出现“一把钥还活着、另一把已经死了”的中间态。**只影响被轮换的账号**，
其它账号的 Key 全程不需要动。按这个顺序：

1. **生成**：`openssl rand -hex 24`（`PROXY_KEY` 前面加 `sk-`）。首次安装时，`install.sh` 生成的 `register.env` 不会自动成为注册表账号；必须先执行 `put-account`，并把命令打印的 `reg_token` 配置到工作区，否则注册会返回 403。`register.env` 只用于旧版升级导入。
2. **私密仓库先改** `proxy.yml`。
3. **注册表**：`put-account --id <账号> --key-file <新 key 文件>`；
   轮换 `REG_TOKEN` 时同时给 `--reg-token <新值>`，并 `systemctl restart cnb-register`。
4. **工作区重启**：正常重启走 `start.sh` 自己重读 `imports:`。
   热重启容易踩坑：`CNB_TOKEN` / `CNB_REPO_SLUG` / `CNB_VSCODE_PROXY_URI`
   都在 `/etc/profile` 里，非登录 shell 读不到，必须显式传：

   ```bash
   getvar() { grep -m1 "^export $1=" /etc/profile | cut -d'"' -f2; }
   cd /workspace/proxy && pkill -f "node server.mjs"; sleep 1
   CNB_TOKEN=$(getvar CNB_TOKEN) CNB_REPO_SLUG=$(getvar CNB_REPO_SLUG) \
   PROXY_KEY=<新 KEY> REG_TOKEN=<新 TOKEN> REGISTER_URL=https://<域名>/ops/register \
     nohup node server.mjs > proxy.log 2>&1 &
   sleep 5 && curl -s 127.0.0.1:9001/health
   ```

5. **客户端**换 key 并重启。
6. **双向验收**（含“别的账号没被牵连”）：

   ```bash
   curl -s -o /dev/null -w 'new key: %{http_code}\n' https://<域名>/v1/models -H "Authorization: Bearer <新>"
   curl -s -o /dev/null -w 'old key: %{http_code}\n' https://<域名>/v1/models -H "Authorization: Bearer <旧>"  # 期望 401
   curl -s -o /dev/null -w 'other:   %{http_code}\n' https://<域名>/v1/models -H "Authorization: Bearer <B 账号>"
   curl -s -o /dev/null -w 'old reg: %{http_code}\n' -X POST https://<域名>/ops/register \
     -H "X-Reg-Token: <旧 TOKEN>" -H 'Content-Type: application/json' -d '{"uri":"https://<bid>-9001.cnb.run"}'  # 期望 403
   ```

系统级 Key 的轮换是另一条独立路径：`put-pool --key-file /root/.cnb/pool.new`
（不给 `--chain` 就保留现有链），中继按 mtime 热加载，**不需要重启**。
验收：新 Key 200 / 旧 Key 401 / 账号级 Key 仍 200。之后记得换掉客户端里的 Key。

## 8. 全部可配环境变量

除 `.env.example` 模板外，以下变量由代码直接读取（都有默认值，一般不用改）：

| 变量 | 默认 | 读取者 | 作用 |
|---|---|---|---|
| `CNB_ACCOUNTS_FILE` | `/etc/cnb-ai/config/accounts.json` | 中继、注册服务、看门狗 | 账号注册表（systemd 已固定） |
| `CNB_POOL_STATE_FILE` | `/etc/cnb-ai/config/pool-state.json` | 中继 | 积分池指针（systemd 已固定） |
| `CNB_POOL_HOME` | `/opt/cnb-imgre` | CLI | `cnb_pool.py` 所在目录（非标准安装布局才需要） |
| `CNB_QUOTA_ERRCODES` | 空（内置 `402`） | `cnb_pool.py` | 追加「额度用尽」的 errcode，逗号分隔 |
| `CNB_RELAY_BODY_BUFFER_BYTES` | `536870912` | imgsanitize.py | 中继共享原始请求体预算 |
| `CNB_RELAY_LISTEN_PORT` | `9004` | imgsanitize.py | 中继监听端口；蓝绿更新时可让新旧实例并存，nginx 仍指向所选端口 |
| `REGISTER_ENV_FILE` | `/root/.cnb/register.env` | cnb-register.py | 仅升级时导入 `primary` 用 |
| `REGISTER_SEED_KEY_FILE` | `/root/.cnb/client-key` | cnb-register.py | 升级时 `primary` 的客户端 Key |
| `REGISTER_PORT` | `9003` | cnb-register.py | 注册服务监听端口（nginx 里要同步） |
| `UPSTREAM_PORT` | `9001` | cnb-register.py | 注册 URI 未带端口时的默认端口 |
| `REGISTER_HEALTH_TIMEOUT` | `5` | cnb-register.py | 候选工作区 `/health` 探测超时（秒） |
| `REGISTER_READ_TIMEOUT` | `10` | cnb-register.py | 读请求体超时（秒） |
| `FIXED_URL` | 见模板 | watchdog | 必填；未设置直接 `exit 78`，不探测 |
| `CNB_ACCOUNTS_FILE` | `/etc/cnb-ai/config/accounts.json` | watchdog | 默认路径；文件缺失直接 `exit 78`，已存在但读取/JSON 解析失败则 `exit 1` |
| `FAKEDEATH_STOP_WAIT` | `5` | watchdog | stop 与 start 之间的等待（秒） |
| `CNB_API`、`WATCHDOG_LOG`、`WATCHDOG_STATE_DIR`、`PYTHON` | 见模板 | watchdog | 平台基址、日志、状态目录、解释器 |

> **注册表损坏时不会被当成空文件。** `cnb-register.py` 只在文件**不存在**时按空注册表
> 处理并在启动时导入 `primary`；文件存在但解析/校验失败时，它拒绝改写，
> `/ops/register` 与 `GET /` 返回 `503 account registry is unusable`。手工改坏注册表
> （少个逗号、端口写错）不会再顺带删掉其它账号的 Key 摘要与令牌。

`cnb-register.py`、`cnb-ai-watchdog.sh`、`imgsanitize.py` 的注释指向本文件。

## 9. 仍然没有验证过的事

诚实记录，免得后续重复推导：

- **多账号并发恢复没有被真机演练过**：单账号的 cron 重注册与看门狗重启路径有
  2026-11-04/05 的观测；多账号版的状态文件按账号隔离是代码与离线测试保证的，
  上线后应按 §6 对每个账号各演练一次。
- **工作区回收时 `start.sh` 自注册这条路径没有被直接观测到**：被观测到的是
  cron 重注册（82 秒恢复），两者共用同一套 `imports:` + `POST /ops/register`
  逻辑。2026-11-04→05 夜间确实发生过一次回收且域名跟上了，但在没有抓启动
  日志之前应把它归功于 cron。
- **积分池的月份边界只由离线测试覆盖**（`tests/test_pool.py` 的
  `PoolMonthBoundaryTests` / `PoolMonthRolloverTests`）；真实的跨月切换发生在
  服务器上，还没有在真机跨过一次自然月。旧状态文件的 mtime 兜底行为也只在
  离线测试里验证过。
- **仓库可见性不能通过 CNB OpenAPI 修改**（`PATCH /{repo}` 只接受
  description/site/topics/license）。把代码仓库设为私有是页面上的手动操作。
- **OpenAPI 不能删除仓库**：`DELETE /{repo}` 在 `group_protection=1` 时返回
  `412 errcode 9`（root group management rules）。`PUT /<group>/-/settings`
  可以临时置 `group_protection:0`，但 `Secret` 可见性的仓库仍然拒绝 token
  访问（`403 Secret repos do not support token access`），只能页面删。
- 离线回归测试不能证明故障恢复能力；控制器改动必须重新部署并跑 §6 的演练。
