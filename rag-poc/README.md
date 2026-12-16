# 公众号馆藏 RAG 离线 PoC（归档参考）

> [!NOTE]
> 仓库主服务由 [support_backend](../support_backend/) 提供，`wechat-relay.service` 配置使用 `rag-poc/.venv` 构建并加载仅收录 `0.*` 文档的索引 `rag-poc/index_v2/`（详见 [系统架构](../docs/architecture.md) 与 [模型配置](../docs/model-config.md)）。本目录只保留离线 PoC CLI（`rag_poc.cli` -> 默认 `rag-poc/index/`）及旧单机回滚路径。这些仓库文件不证明线上服务当前状态。

## 概述

- 框架基于 LlamaIndex（本地 `SimpleVectorStore`），支持解析可读取文本的 `.pdf`、`.txt`、`.md`（不含扫描件 OCR）。
- 首次运行会把 LlamaIndex 随包提供的 NLTK stopwords/Punkt 资源复制到私有缓存 `rag-poc/.cache/nltk_data/`（目录 `0700`、文件 `0600`），不联网下载且保留 NLTK 路径安全检查。
- 凭据、`.env`、`.venv/`、`.cache/` 与生成索引（`index/`、`index_v2/`）均不提交 Git。

## 安装与配置

要求 Python 3.11+ 与 [uv](https://docs.astral.sh/uv/)，依赖均安装在本目录：

```bash
cd rag-poc
uv sync --locked
cp .env.example .env
```

编辑 `rag-poc/.env` 填入 OpenAI 兼容的 6 项配置（不要复用微信凭证）：

| 环境变量 | 说明 |
|---|---|
| `RAG_LLM_API_BASE` / `RAG_LLM_API_KEY` / `RAG_LLM_MODEL` | 对话 LLM 端点、密钥与模型 ID |
| `RAG_EMBEDDING_API_BASE` / `RAG_EMBEDDING_API_KEY` / `RAG_EMBEDDING_MODEL` | 向量 Embedding 端点、密钥与模型 ID |

校验配置：

```bash
# 仅本地格式校验（不发网络请求）
uv run --locked python -m rag_poc.cli check-config --only-config

# 发送合成探针验证远程连通性（超时约 10s、不重试、不含读者隐私）
uv run --locked python -m rag_poc.cli check-config --live
```

## 离线建库、查询与测试

```bash
# 默认读取 corpus/、写入 index/（分块 512 / 重叠 80，检索 top-k=4 / 阈值 0.2）
uv run --locked python -m rag_poc.cli index --chunk-size 512 --chunk-overlap 80
uv run --locked python -m rag_poc.cli query "合成问题：开放时间是什么？" --top-k 4 --min-score 0.2

# 运行本目录单元测试
uv run --locked python -m unittest discover -s tests -v
```

检索结果低于相似度阈值时直接拒答；通过阈值后由 `CitationQueryEngine` 核对 `source_nodes` 序号并附带本地截断摘录，剔除模型自行生成的链接。所有异常均脱敏输出，不打印底层 API 密钥、请求头或完整端点。
