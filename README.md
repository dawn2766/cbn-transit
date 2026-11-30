# cbn-transit

把 CNB 平台的模型转成一个**域名固定**、可直连的 OpenAI / Anthropic 兼容 API，并让**多个 CNB 账号共用一个域名**：客户端换一个 API Key 就用另一个账号的额度。

工作区内的适配层见 [cnb2dsh](https://cnb.cool/Dawn2766/cnb2dsh)；本仓库负责它之外的中转层。

## 为什么需要它

工作区端口代理打印的 `https://<子域名>-9001.cnb.run` 有三个问题：**子域名约每 18 小时漂移一次**、**网关有 10 MiB 请求体上限且会拦截部分提示词/图片编码**、**工作区会休眠**。本仓库用一个永久域名包住它们。

## 能力

| 能力 | 说明 |
|---|---|
| 固定域名 | 永久域名 + 工作区自注册；切换上游不 reload nginx、不重启中继 |
| 多账号 | 一个域名服务多个 CNB 账号；**API 地址不变，换 Key 即换账号额度** |
| 双重自愈 | CNB 侧 5 分钟 cron 重注册；服务器侧看门狗每分钟逐账号探活，确认代际未变才重启工作区 |
| 图片预算 | **唯一的限制是网关的请求体大小（10 MiB）**；只有请求体超过它才压缩/省略最旧图片。装得下的请求体一律原样转发：不因图片大、图片多、或头部不可读而做任何处理 |
| 指纹中和 | 仅替换 `system`/`developer`/`assistant` 中两处会触发 `400/11128` 的子串；用户轮次与图片字节不动 |
| 配对修复 | 仅在本地确实修复了工具配对时重试一次 `11133`，不盲目重放 |
| 回收期语义 | 把回收期的 302/伪 401/gateway 错误转成可重试的 `503` + `Retry-After` |
| 协议 | OpenAI `/v1/chat/completions`（含 SSE）、`/v1/models`；Anthropic `/v1/messages`、`/v1/messages/count_tokens` |

未命中指纹、且体积不超过网关预算 1/5（约 2.0 MiB）的请求**字节级原样转发，既不解析也不做图片预算**：工作区代理只会给它加上 `,"stream":true`、把数字重写成最短形式（实测最坏 4.4×），不可能放大到 5 倍，所以这个阈值是推导出来的上界而不是猜测。更大的请求先解析并按网关线路预算复核，只有确实超过 10 MiB 的请求才会压缩或省略图片。

中继**不复制上游并不存在的图片限制**：没有单图大小上限、图片张数上限、内联图片总量上限、像素或边长上限。请求体装得下就是可接受，图片字节原样转发——这既省掉无谓的编解码，也保住了 prompt cache 的前缀。不绕过鉴权/额度/模型权限，不提升上下文窗口，不缓存对话。

## 多账号是怎么工作的

```
客户端  baseURL=https://<域名>/v1  + Bearer <该账号的 KEY>
  │
  ▼  nginx :443  （所有 API 路径都进中继；nginx 不再持有上游地址）
     ├─ /ops/register ─→ cnb-register.py :9003 ─→ accounts.json
     └─ /*  ──────────→ imgsanitize.py :9004
                            │  用 Key 查 accounts.json → 选账号
                            ▼
                    https://<该账号的工作区>.cnb.run
```

三条不变量：

1. **Key 选账号，且只选一个。** Key 在注册表里只存 sha256；未注册的 Key 在中继层就被 `401` 拒绝，**不会**落到任何工作区。
2. **前转的仍是客户端自己的 Key。** 账号的客户端 Key 同时就是该账号工作区的 `PROXY_KEY`，所以每个工作区仍是对自己 Key 的最终裁判；中继不替换凭据。
3. **一个账号的重注册只能推动自己的上游。** 每个账号有独立 `REG_TOKEN`（`X-Reg-Token`），互不通用。

注册表是唯一事实源：`/etc/cnb-ai/config/accounts.json`（root 600）。中继按 mtime 热加载，注册服务原子改写它，看门狗读它决定探谁、重启谁。

## 部署

### 1. CBN 账号与权限

每个要接入的账号都要：注册 <https://cnb.cool>、创建**组织**、把代码仓库与秘钥仓库放在其下。

- 上游是 `https://api.cnb.cool/<org>/<repo>/-/ai-ide/v2/chat/completions`，需要**工作区网络 + 流水线注入的 `CNB_TOKEN`**（平台凭证，不是页面 API Key）。
- AI credits、开发核时、CI 核时**分开计量**，各自有额度，**按账号各算各的**。

每个账号要生成两类密钥（统一 `openssl rand -hex 24`）：

| 密钥 | 使用者 | 存放位置 |
|---|---|---|
| `PROXY_KEY` | 你的客户端；同时也是该账号工作区的 `PROXY_KEY` | 该账号的秘钥仓库 |
| `REG_TOKEN` | 工作区 → 中转端注册（**每账号一个**） | 该账号的秘钥仓库 **和** 注册表 |
| CNB 个人令牌 | 看门狗调 CNB API（**每账号一个**） | 仅服务器注册表 |

### 2. 每个账号一份 cnb2dsh 工作区

复制 [cnb2dsh](https://cnb.cool/Dawn2766/cnb2dsh) 到该账号的组织（仓库名可相同，**两个账号的仓库完全独立**），其 `.cnb.yml` 有两个任务：

| 任务 | 触发 | 作用 |
|---|---|---|
| `$: vscode:` | 页面点「云开发」 | 跑 `deploy/start.sh` 启动 `server.mjs`，打印 `PROXY_URI` |
| `main: "crontab: */5 * * * *":` | 每 5 分钟 | 无运行工作区则启动，有则重注册 |

```yaml
$:
  vscode:
    - docker:
        image: cnbcool/default-dev-env:latest
      imports:
        - https://cnb.cool/<org>/<secrets>/-/blob/main/proxy.yml
      env:
        REGISTER_URL: https://<域名>/ops/register
      runner:
        cpus: 2
      services:
        - name: vscode
          options:
            keepAliveTimeout: 18h   # 不设会被约 10 分钟回收一次
        - docker
      stages:
        - name: start-ai-proxy
          script: |
            bash "$(pwd)/deploy/start.sh"
```

启动后日志应出现 `proxy self-check: health OK` 与 `registered upstream to relay`。注册失败**非致命**（cron 兜底），不要改成 `exit 1`。

> cron 键必须写在与默认分支对应的分支键下，否则静默不触发。

### 3. 秘钥仓库隔离（每个账号一个）

私有仓库 `proxy.yml`：

```yaml
PROXY_KEY: "sk-<随机>"
REG_TOKEN: "<该账号的 REG_TOKEN，与注册表一致>"
REGISTER_URL: "https://<域名>/ops/register"
```

设置 → 保护/导入范围 → `allow_slugs: <org>/<code-repo>`。

> **`env:` 会静默覆盖 `imports:`**。凭据只能出现在 `imports:`；两处都写时流水线看似正常，明文却已进 git 历史。

推送前检查（工作区与历史都要查）：

```bash
git grep -nE 'sk-[0-9a-f]{16,}|REG_TOKEN:\s*\S' -- . || echo clean
git log -p -- .cnb.yml | grep -E 'sk-[0-9a-f]{16,}' && echo "历史已泄露 → 直接轮换"
```

> `PROXY_KEY` 必须与注册表里该账号的客户端 Key **完全一致**：中继前转的就是这个 Key，工作区要用它验你自己。

### 4. 中转与固定域名

前置：一个可编辑 DNS 的域名、一台公网 VPS（443 对公网开放，供工作区回连注册），装有 `nginx`、`python3`、`pillow`。

```bash
git clone https://github.com/dawn2766/cbn-transit.git && cd cbn-transit
sudo ./install.sh --domain ai.example.com --email you@example.com
```

装代码 → 建注册表 → 按域名渲染 nginx vhost → 申请证书 → 启动并自检。幂等，可重复执行。工作区代理不在默认端口时加 `--port`。

<details>
<summary>手动步骤</summary>

```bash
sudo install -d /opt/cnb-imgre
sudo install -m 755 deploy/imgsanitize.py    /opt/cnb-imgre/
sudo install -m 755 deploy/cnb-register.py   /opt/cnb-imgre/
sudo install -m 644 deploy/image_budget.py   /opt/cnb-imgre/
sudo install -m 644 deploy/cnb_accounts.py   /opt/cnb-imgre/
sudo install -m 755 deploy/cnb_accounts.py   /usr/local/bin/

sudo install -d -m 700 /etc/cnb-ai/config
printf '{\n  "version": 1,\n  "accounts": {}\n}\n' | sudo tee /etc/cnb-ai/config/accounts.json
sudo chmod 600 /etc/cnb-ai/config/accounts.json

sudo install -m 755 deploy/cnb-register.py /opt/cnb-imgre/
sudo install -m 644 deploy/systemd/cnb-imgsanitize.service deploy/systemd/cnb-register.service /etc/systemd/system/

sudo install -m 644 deploy/nginx/conf.d/cnb-imgsanitize.conf \
                  deploy/nginx/conf.d/cnb-register-ratelimit.conf /etc/nginx/conf.d/
sudo sed 's/ai\.example\.com/你的域名/g' deploy/nginx/sites-available/ai.example.com \
  | sudo tee /etc/nginx/sites-available/你的域名
sudo ln -sfn /etc/nginx/sites-available/你的域名 /etc/nginx/sites-enabled/

sudo certbot --nginx -d 你的域名
sudo systemctl daemon-reload && sudo systemctl enable --now cnb-register cnb-imgsanitize
sudo nginx -t && sudo systemctl reload nginx
```

</details>

vhost 里四处不能省：`client_max_body_size 0` 与 `proxy_request_buffering off`（准入交给中继与工作区的 JSON 401/413/503，nginx 不要抢先回 HTML 413、也不要把上传落到磁盘）、`proxy_buffering off`（否则流式卡住）、以及**所有 API 路径都指向 `cnb_imgsanitize`**（多账号下 nginx 不再持有上游地址，key→账号只能在中继里决定）。

### 5. 创建账号（每账号一次）

```bash
# 1) 客户端 Key 与 CNB 个人令牌各写一个文件（600）
printf '%s' '<客户端 Key，同时是工作区 PROXY_KEY>' | sudo tee /root/.cnb/key.<id> >/dev/null
printf '%s' '<CNB 个人令牌>'                          | sudo tee /root/.cnb/cnb.<id> >/dev/null
sudo chmod 600 /root/.cnb/key.<id> /root/.cnb/cnb.<id>

# 2) 写进注册表；会打印该账号的 reg_token，抄进它的秘钥仓库
sudo python3 /usr/local/bin/cnb_accounts.py --path /etc/cnb-ai/config/accounts.json \
  put-account --id <id> --key-file /root/.cnb/key.<id> \
  --repo <org>/<cnb2dsh 仓库> --port 9001 \
  --reg-token "$(openssl rand -hex 24)" \
  --cnb-token-file /root/.cnb/cnb.<id>

sudo python3 /usr/local/bin/cnb_accounts.py --path /etc/cnb-ai/config/accounts.json list
```

升级已有单账号部署时**不必手工迁移**：`cnb-register.py` 启动时会把 `/root/.cnb/register.env` 的 `REG_TOKEN` 与 `/root/.cnb/client-key` 里的客户端 Key 折成 `primary` 账号，老客户端继续可用。

看门狗（建议开启）：

```bash
sudo cp deploy/env/cnb-ai-watchdog.env.example /etc/cnb-ai-watchdog.env
sudo chmod 600 /etc/cnb-ai-watchdog.env      # 填 FIXED_URL（其余读注册表）
sudo install -m 755 deploy/cnb-ai-watchdog.sh /usr/local/bin/
echo '* * * * * /usr/local/bin/cnb-ai-watchdog.sh >/dev/null 2>&1' | sudo crontab -
```

部署前的判断项、密钥隔离与轮换顺序、证书续期会静默改坏 vhost 的坑，
见 [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)。

## 客户端接入

```python
# OpenAI SDK：只换 api_key 就换账号，地址不变
OpenAI(base_url="https://<域名>/v1", api_key="<该账号的 Key>")

# Anthropic SDK：源站地址不带 /v1
Anthropic(base_url="https://<域名>", api_key="<该账号的 Key>")
```

DSH 的桌面系统提示词含两处会被网关判为「未通过渠道校验」的指纹，**必须走中继层**；直连工作区 `PROXY_URI` 会得到 `400 / 11128`。

## 验证

```bash
BASE_URL=https://<域名> PROXY_KEY=<A 账号 Key> OTHER_KEY=<B 账号 Key> ./smoke-test.sh
```

依次检查 health → models → 错密钥 401 → **另一账号独立路由** → 补全 → SSE 分块 → Anthropic，首个失败即定位到具体层。

## 边界与排障

**硬边界**：网关请求体 **10 MiB 不可配置**；`11128` 由提示词指纹触发且不重试；工作区约 18 小时回收一次；额度分三类且模型价格可能调整；**额度按账号各算各的**，本仓库只做路由，不做配额池化。

| 现象 | 处理 |
|---|---|
| 某 Key 突然 401，其它 Key 正常 | 该账号的 Key 与注册表不一致，或注册表被改写。`cnb_accounts.py list` 看账号是否在册 |
| 某 Key 502/503，其它 Key 正常 | 只影响该账号：它的工作区在回收/未注册。等 cron（≤5 分钟）或看门狗（≤1 分钟） |
| 全部 Key 都 401 | 注册表损坏或不可读（root 600 + 路径）。`journalctl -u cnb-imgsanitize` 有 `accounts unusable` |
| 构建日志 `register skipped` | `imports:` 未生效或键名不一致 |
| `/ops/register` → 403 | 该账号的 `REG_TOKEN` 与注册表不一致 |
| 502 + `no resolver defined` | 老版本 vhost 残留（多账号版已不需要 resolver） |
| HTML 413 | 有别的 nginx 层加了 `client_max_body_size`；本仓库 vhost 是 `0` |
| `413 … limit 10.00MB` | 网关硬上限，减少图片或压缩历史 |
| 流式一次性返回 | `proxy_buffering` 未关 |

重注册（不必等 cron）：

```bash
curl -X POST https://<域名>/ops/register -H "X-Reg-Token: <该账号的 REG_TOKEN>" \
  -H 'Content-Type: application/json' -d '{"uri":"https://<当前子域名>-9001.cnb.run"}'
```

密钥轮换顺序（**按账号**，不影响其它账号）：生成 → 更新该账号秘钥仓库 → 更新注册表里的 Key 摘要与/或 `REG_TOKEN` → 重启该账号工作区 → 客户端换 Key → 验收「新 Key 200 / 旧 Key 401 / 其它账号 Key 仍 200」。

证书续期后务必复查 vhost 仍把 API 路径指向中继，再 `nginx -t`。

更细的逐层排查与紧急处置见 [docs/OPERATIONS.md](docs/OPERATIONS.md)；部署前的
判断、密钥隔离与轮换顺序、证书续期会毁掉 vhost 这类静默坑，见
[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)。

## 仓库结构

```
install.sh                 一键安装/更新
smoke-test.sh              分层自检（支持 OTHER_KEY 验证双账号）
deploy/imgsanitize.py      请求中继 + 按 Key 选账号
deploy/cnb_accounts.py     注册表读写/校验/命令行
deploy/image_budget.py     图片预算
deploy/cnb-register.py     自注册接收（每账号 Token）
deploy/cnb-ai-watchdog.sh  逐账号恢复控制器
deploy/{systemd,nginx,env}/  部署模板
tests/                     离线回归（无需凭据，全合成数据）
docs/OPERATIONS.md         排障手册
docs/DEPLOYMENT.md         部署判断与密钥轮换
```

## 许可

[MIT](LICENSE)。`cnb-register.py` 与 `cnb-ai-watchdog.sh` 同源于 cnb2dsh；`imgsanitize.py` / `image_budget.py` 是在其基础上按生产环境演化的版本。

CNB 的接口、额度与内容策略由平台决定并可能随时调整；本仓库只做兼容与中转，不代表平台承诺。
