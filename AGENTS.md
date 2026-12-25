# AGENTS 開發指南

本文件定義本專案中所有代理（Agents）的開發規範和工作流程，內容以 CLAUDE.md 為基礎並刪除了僅限 Claude 的部分。這些指令在發生衝突時優先於使用者提示。

---

## 溝通與語言

- 規格、計畫、任務與溝通：使用正體中文
- 程式碼註解、識別符、Git 訊息、技術文件、配置：使用英文

---

## 專案重點與原則

- 主要技術：Python 3.11+（uv 管理）、SQLite（主要）、PostgreSQL（次要）、Spec Kit
- 取向：正確性與一致性優先，小且明確的變更，遵循既有模式
- 工具限制：除非明確要求，不引入 pip/poetry/venv 等替代工具

---

## 工具與環境

### Python 套件管理

- 僅使用 uv：
  - 安裝：`uv add <package>`
  - 移除：`uv remove <package>`
  - 同步：`uv sync`
  - 執行：`uv run <script>.py`、`uv run pytest`、`uv run ruff`

### Shell 工具偏好

- 搜尋檔案：`fd`（無法使用時可改用同類工具）
- 搜尋文字：`rg`
- 程式碼結構：`ast-grep`
- 互動選擇：`fzf`
- JSON：`jq`
- YAML/XML：`yq`

---

## Git 工作流程

- 分支：`<action>/<description>`（例：`feat/integrate-line`）
- 提交：`<action>(module): <message>`（例：`fix(linebot): handle empty messages`）
- actions：`feat` `fix` `refactor` `docs` `test` `style` `chore`

---

## 進度與提交（必做）

- 預設流程：先完成實作與驗證 → 等使用者確認 OK → 再進行提交與更新進度檔。
- 只要使用者尚未明確確認（例如「OK/可以收尾/可以 commit」），**不要主動 commit**。
- 同一件事情若需要多輪小修正，請避免拆成多個 commit：
  - 優先將變更集中在單一 commit（同一個 action/module/message）
  - 若已經產生多個 commit，除非使用者明確要求整理 history，否則不要自行 rebase/squash
- 使用者確認後才進行：
  - 以符合規範的 commit message 提交「本次實際修改的檔案」
  - 同步更新對應的進度檔（例如：`specs/004-prompt-refactor/progress.md`），在「已完成變更」內補上摘要與 commit hash

## 指令：「讀取進度」

- 當使用者下「讀取進度」且未指定路徑時：
  - 預設讀取：`specs/004-prompt-refactor/progress.md`
- 若使用者指定檔案/路徑，則以使用者指定為準。

---

## Spec Kit 流程

**暫時狀態**：Spec Kit 工具目前無法使用，開發期間可暫時跳過 `/prompts:specify-*` 指令與 `specify check`；待工具恢復後再回到以下流程。

1. Specify：撰寫使用者故事與驗收標準（/prompts:specify-specify）
2. Plan：技術規劃（/prompts:specify-plan）
3. Clarify：釐清需求（/prompts:specify-clarify）
4. Tasks：拆解任務（/prompts:specify-tasks）
5. Implement：執行開發（/prompts:specify-implement）
6. Analyze：驗證一致性與品質（/prompts:specify-analyze）

### 快速參考

- `/prompts:specify-constitution`：憲章
- `/prompts:specify-specify`：功能規格
- `/prompts:specify-plan`：實作規劃
- `/prompts:specify-tasks`：任務清單
- `/prompts:specify-implement`：開發執行
- `/prompts:specify-analyze`：一致性與品質檢查

**恢復後規範**：工具恢復可用時，**必須**在功能視為就緒、提交或合併之前執行 `specify check`。

## Active Technologies
- Python 3.11+ + Flask, OpenAI SDK, LINE Messaging API SDK (005-cashflow-intents)
- SQLite（主要資料）、Vercel KV（最後一筆交易暫存） (005-cashflow-intents)

## Recent Changes
- 005-cashflow-intents: Added Python 3.11+ + Flask, OpenAI SDK, LINE Messaging API SDK
- 2026-12-06: Added local SQLite analytics dashboard, dedicated Telegram bot, Gmail missing-expense scanner, configurable recurring rules, local PDF statement `/cc` runner, and cloud invoice CSV importer. Architecture handoff notes live in the private config repository; see [docs/PRIVATE_CONFIG.md](docs/PRIVATE_CONFIG.md)
