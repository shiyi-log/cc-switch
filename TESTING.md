# 测试文档

本文档说明 CC Switch Bridge 的本地测试、定向测试和提交前检查流程。
项目使用 Django、pytest、pytest-django、pytest-asyncio 和 respx。测试默认使用项目配置的 Django settings，并通过 pytest-django 管理测试数据库。

## 环境要求

- Python `>=3.12`
- [uv](https://docs.astral.sh/uv/)
- 在仓库根目录执行命令

首次准备本地环境时运行：

```bash
uv sync --frozen
```

`--frozen` 要求严格使用 `uv.lock` 中记录的依赖版本。依赖安装失败时，先确认 Python 版本和 uv 版本，再检查网络或包缓存。

## 标准测试流程

提交代码前，执行与 GitHub Actions 相同的三步检查：

```bash
uv sync --frozen
uv run python manage.py check
uv run pytest -q
```

第二步检查 Django 配置和项目初始化问题。第三步运行全部自动化测试。当前 CI 在 push、Pull Request 和手动触发时执行同样的流程。

只运行全量测试时可以使用：

```bash
uv run pytest
```

## 定向测试

按功能模块运行测试：

```bash
# 代理请求、鉴权、失败转移、流式响应和用量记录
uv run pytest bridge/tests/test_proxy.py -q

# 官方额度、官方流式响应和过载转移
uv run pytest bridge/tests/test_official.py -q

# 额度保留线、预算和账号可用性
uv run pytest bridge/tests/test_quota.py -q

# 动态评分、优先级和账号统计
uv run pytest bridge/tests/test_metrics.py -q

# 余额探测和探测失败处理
uv run pytest bridge/tests/test_probe.py -q

# 上游地址、请求头、SSE 和 OpenAI Responses 请求体
uv run pytest bridge/tests/test_upstream.py -q

# CC Switch 请求日志镜像
uv run pytest bridge/tests/test_ccswitch.py -q
```

运行单个测试时，使用完整的测试节点名称：

```bash
uv run pytest bridge/tests/test_proxy.py::test_proxy_falls_back_to_third_party -q
```

排查第一个失败点时，可以停止在首个失败测试并显示详细输出：

```bash
uv run pytest -xvv
```

## 覆盖范围

| 测试文件 | 主要覆盖内容 |
| --- | --- |
| `test_ccswitch.py` | 将请求结果镜像写入 CC Switch 数据库 |
| `test_metrics.py` | 渠道动态评分、优先级、速度指标、慢渠道和轮换 |
| `test_official.py` | 官方额度优先级、保留线、SSE 完整性和失败转移 |
| `test_probe.py` | 余额格式解析、余额探测、缓存和探测失败记录 |
| `test_proxy.py` | 代理鉴权、请求转发、重试、流式响应、用量和日志接口 |
| `test_quota.py` | 利用率解析、时间戳、保留线、预算和并发占用 |
| `test_upstream.py` | 上游 URL、认证请求头、SSE 解析和 Responses 请求体处理 |

测试重点覆盖以下行为：

- 官方账号达到保留线后切换到第三方渠道
- 渠道余额不足、模型不可用或上游返回错误时进行失败转移
- SSE 流式响应在完成前后的用量记录和完整性处理
- 动态评分对延迟、速度、价格、成功率和优先级的综合排序
- 上游请求头清理、OAuth 和 API key 认证，以及 OpenAI Responses 兼容处理
- 余额探测结果写入使用窗口，探测失败时保留账号并记录错误

## 外部服务隔离

自动化测试不依赖真实上游账号、真实 API key 或在线额度接口。

- HTTP 请求通过 `respx` 拦截并返回固定响应
- 需要数据库的测试由 pytest-django 管理测试数据库和事务
- CC Switch 镜像测试使用 `tmp_path` 创建临时 SQLite 文件
- 测试中的凭据是占位值，仅用于断言请求头和路由行为

因此，测试通过表示代码逻辑满足测试场景，不代表本机真实账号、Docker 服务或远程上游已经完成联调。涉及真实服务的验证需要单独执行，并记录环境和结果。

## 失败排查

### 依赖或 Python 版本错误

确认解释器版本和锁文件依赖：

```bash
python3 --version
uv --version
uv sync --frozen
```

### Django 检查失败

先单独运行：

```bash
uv run python manage.py check
```

根据输出检查环境变量、Django settings、迁移文件和导入错误。不要使用生产数据库排查自动化测试失败。

### 测试数据库或残留进程影响结果

测试应使用 pytest-django 创建的隔离数据库。先停止占用本地服务的开发进程，再重新运行失败的测试。运行测试不会要求启动桥接服务、sub2api 或真实上游。

### 只重跑失败测试

先使用 `-xvv` 获取完整堆栈，再按测试文件或节点重跑：

```bash
uv run pytest -xvv
uv run pytest bridge/tests/test_proxy.py::test_proxy_falls_back_to_third_party -q
```

## 提交前检查

完成测试后，确认差异、空白字符和工作树状态：

```bash
git diff --check
git status --short
```

提交信息应说明本次改动的目的。测试文档或测试代码发生变化时，至少运行受影响文件，并在改动涉及共享路由、额度或上游逻辑时运行全量测试。
