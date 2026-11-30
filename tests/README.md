# 离线回归测试

本目录是中转端（`deploy/`）的离线回归套件，**不联网、不需要任何 CNB 凭据**：
请求体、图片与工作区响应全部是合成数据。

## 运行

在仓库根目录执行（Windows / Linux 相同）：

```bash
python -B -m unittest discover -s tests -p 'test_*.py' -v
```

单个文件：

```bash
python -B -m unittest discover -s tests -p 'test_pool.py' -v
```

依赖：

- Python 3.10+（服务器上 3.10.12；套件也在 3.12 上验证过）
- Pillow（`image_budget.py` 导入 PIL）：`pip install pillow`
- 看门狗用例需要 `bash`。Windows 上会自动找 Git for Windows 自带的
  `bash.exe`（系统自带 `System32\bash.exe` 是 WSL 启动器，不可用）；
  找不到时这些用例 `skipUnless` 跳过，其余用例照常运行。
  也可以用 `DEPLOY_TEST_BASH` 直接指定 bash 路径。

Windows 控制台遇到中文输出乱码时先设置：

```powershell
$env:PYTHONIOENCODING='utf-8'; $env:PYTHONUTF8='1'
```

## 文件

| 文件 | 覆盖对象 |
|---|---|
| `test_accounts.py` | `deploy/cnb_accounts.py` 注册表格式（只存 Key 摘要、Token 唯一、非法文档拒绝）+ `deploy/imgsanitize.py` 多账号路由（Key→账号、未知 Key 在读书之前 401、未注册账号 503、前转仍是客户端自己的 Key、注册表损坏时 fail closed）+ `cnb-register.py` 账号隔离 |
| `test_pool.py` | 积分池：额度判据（402/errcode/中英文措辞 vs 11128/11133/413/限流/5xx 的区分）、链顺序与指针、见底才切号、切了就一直用、一轮见底不循环、其他错误不切、传输失败不切、成员缺工作区/缺 Key 被跳过、并发切换、月份边界（`epoch` 的北京时区月份名、过期指针读作未设置、无 `epoch` 的旧文件按 mtime 判月、新月份从链头重试、新月份内的切换重新落盘）、注册表 `pool` 段校验、CLI `put-pool`/`rotate-pool`/`show-pool`、`/pool/state` 管理接口（系统级 Key 鉴权、改链、改当前账号、坏请求不写入） |
| `test_imgsanitize.py` | `deploy/imgsanitize.py`：指纹中和、字节级透传、11133 单次配对修复、准入与预算（413/503/408）、`_BodyBuffers` 记账、chunked 透传、401/302→503、5xx 不重放、8 路并发流释放预算、装得下的请求体不跑编解码；`deploy/image_budget.py`：10 MiB 网关预算的压缩/省略、装得下即原样返回（大图/多图/头部不可读的图都不处理）、超预算时从最旧图开始删、`wire_size`/`_number_padding`；`_UpstreamPool` 与 `open_upstream` 连接复用 |
| `test_register.py` | `deploy/cnb-register.py`：按 Token 定位账号、只改自己账号、候选健康检查、未知 Token 不写盘、注册接口的读超时 |
| `test_watchdog.py` | `deploy/cnb-ai-watchdog.sh`：用假的 `curl`/API 驱动 `fake_death`、`list_running_info`、`probe_url`、锁占用；注册表→账号行解析（缺 repo/token 的账号不被监视） |
| `test_deployment_config.py` | `deploy/nginx/sites-available/ai.example.com`：所有 API 路径都进中继、不重试 POST、不缓冲 SSE、上传准入交给中继、保留 503 + Retry-After、上游 map 已移除 |

## 注意

- 不修改 `deploy/` 下的生产代码；测试只读文件、注入假实现（`mock.patch`）。
- 需要 `deploy/` 在 `sys.path` 上才能 import `image_budget` 和 `cnb_accounts`；
  各用例已在加载时插入该路径。
- `relay.Server.daemon_threads = False`（SIGTERM 时要先排空在途请求），
  所以任何启动它的用例都必须 `shutdown()` + `server_close()`，否则进程会挂住。
- 多账号用例用临时 `accounts.json`：`AccountRegistry` 生成文件并把
  `relay.CONF['accounts']` 指过去，测试之间不会互相污染，也不读线上注册表。
- 积分池用例同样用临时状态文件，并按需 `mock.patch` `cnb_pool.current_month`；
  它们不依赖真实时钟，也不会在真实月份边界上偶发失败。
