# pairwise-prompt-version-rollback

## 领域

应用开发

## 主题

提示词版本与回滚

## 说明

版本按快照、回滚按新会话、保存按乐观锁。

## 目录

- `ai/__init__.py`
- `ai/promptver.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_promptver.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
