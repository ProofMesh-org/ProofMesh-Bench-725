# 独立科研知识大仓指引

原仓内 `kb/`（含 `kb/v3/` 55 张种子卡、8 份 Lean 4 证明、分片知识库与审计脚本）已完整迁出至独立公开大仓：

- **外部知识大仓**：https://github.com/ProofMesh-org/ProofMesh-KB-725-1227
- **大黑板置顶一页总览**：https://github.com/ProofMesh-org/ProofMesh-KB-725-1227/blob/main/BLACKBOARD.md
- **第三方工具库注册表**：https://github.com/ProofMesh-org/ProofMesh-KB-725-1227/blob/main/tools/registry.json

## 本地与 CI 挂载方式

```bash
git clone https://github.com/ProofMesh-org/ProofMesh-KB-725-1227.git external_kb
export PM1227_KB_REPO_DIR="$PWD/external_kb"
export PM1227_KB_V3_ROOT="$PWD/external_kb/kb/v3"
export PM1227_KB_GITHUB_URL="https://github.com/ProofMesh-org/ProofMesh-KB-725-1227"
```

本仓专注于 **MCP 接入层 + 大黑板通信 + 工具调用与核验基座**；详细知识卡片、Lean 证明与 Agent 自研工具统一沉淀在外部大仓中。
