# MediaResolverAPI

risk-tier: internal
verify-remote: gate.yml
verify-remote-main: deploy.yml

社交媒体链接解析 API；入口在 `app/main.py`，供应商与解析逻辑在 `app/`，客户端协议见 `docs/client.md`，测试在 `tests/`。

Python 需 3.11+。本地安装用 `pip install -e '.[dev]'`，启动用 `uvicorn app.main:app --host 127.0.0.1 --port 8000`；测试用 `pytest`，密钥扫描用 `make lint`。

修改解析或下载行为时，保持客户端文档中的鉴权、Range、异步状态和供应商链契约；勿提交凭据或真实用户数据。
