# Codebase Retrieval Evaluation

- `codebase_retrieval.json`：10 个可判定任务（问题、query、目标文件、预期证据、负例）。
- `run_codebase_eval.py`：在 `tests/fixtures/mini_repo` 的临时工作区副本上运行；
  自动加入一个被排除的 `.env` 以验证敏感项拒绝。
- `results/codebase_retrieval.json`：最后一次真实运行结果。

```powershell
python evals/run_codebase_eval.py
```

不在评测中调用模型、网络或向量库；指标定义和分母见
`specs/context-builder.md` §7。
