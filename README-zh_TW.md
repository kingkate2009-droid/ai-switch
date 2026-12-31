<p align="center"><a href="README-zh_CN.md">简体中文</a> · <a href="README-zh_TW.md">繁體中文</a> · <a href="README.md">English</a></p>

# AI Switch

[![CI (main)](https://github.com/kingkate2009-droid/ai-switch/actions/workflows/ci.yml/badge.svg?branch=main&event=push)](https://github.com/kingkate2009-droid/ai-switch/actions/workflows/ci.yml)

**本機 AI 控制台：統一管理 Key、連接程式開發工具、路由模型請求。**

集中管理供應商與多把 API Key，檢測可用性，預覽設定後同步到相容的已安裝工具，或使用本機閘道的模型組合。內建對話、可觀測工作階段/背景工作及用量統計；供應商實報費用與本機估算分開顯示。

[下載發行版](https://github.com/kingkate2009-droid/ai-switch/releases) · [完整說明（English）](README.md) · [v2.6.0 更新說明](docs/release-notes-2.6.0.md)

## v2.6.0 更新

- **Cherry Studio / Cindy**：官方格式匯入連結；Cindy 另支援完整 JSON。使用者確認匯出，再於用戶端確認，不寫入私有資料庫，不自動同步。
- **智慧閘道**：授權模型組合、獨立用戶端模型 ID、優先順序/輪詢/工作階段保持、輸出前容錯切換、協定轉換、冷卻、預算與去識別請求紀錄。
- **對話與媒體**：串流、可搜尋目標、附件及本機文件文字提取、工具卡片、隔離 HTML/SVG 預覽、歷史匯出還原、原影片工作找回。
- **監控中心**：後端清單、網頁對話生命週期、OpenCode/Codex 原生工作階段、外部 Agent 心跳及協作命令。沒有採集器時明確標示，不虛構工作階段。
- **用量與價格**：Codex 增量匯入/去重、逐模型費率編輯，區分實報/估算/歷史來源未知；快取 Token 未計價時明確顯示。
- **瀏覽器簽到**：Chrome 擴充功能沿用目前登入設定檔、序列批次、持久點擊標記、每日紀錄與失敗原因、北京時間跨日重設、單項五分鐘截止。
- **提示詞與 Skill**：來源可追溯的題庫與 78 個固定提交的原版 Skill 套件，保留各自授權。

## 快速開始

下載 Windows x64、macOS Apple Silicon 或 Linux x64 壓縮檔，解壓後執行 `ai-switch` / `start.sh` / `start.bat`，開啟 **http://127.0.0.1:8787**。目前自動建置不含 macOS Intel，可使用原始碼或本機建置。

### 原始碼（Python 3.11+）

```bash
git clone https://github.com/kingkate2009-droid/ai-switch.git
cd ai-switch
python3 -m venv .venv
source .venv/bin/activate
# Windows: .venv\Scripts\activate
python -m pip install -r requirements.txt
python run.py
```

PDF 提取需要 Poppler（`pdfinfo`、`pdftotext`），影片檢查需要 FFmpeg（`ffprobe`），不包含於桌面二進位檔。macOS：`brew install poppler ffmpeg`；Debian/Ubuntu：`poppler-utils ffmpeg`。

```bash
# Docker（映像包含 Poppler / FFmpeg）
docker compose up -d --build
docker compose logs
# 或依賴本機 Python 環境的 GitHub launcher：
npx github:kingkate2009-droid/ai-switch
```

Compose 僅發布本機 `127.0.0.1:8787`，容器會於啟動日誌列印存取權杖。容器無法自動發現主機工具/瀏覽器，預設 OpenClaw 掛載唯讀。GitHub 發行不代表已發布 npm registry。

首次流程：新增供應商/Key → 選模型檢測 → 檢查後端安裝/協定及預覽 → 確認同步 → 在工具或對話測試。**檢測與測試訊息可能消耗額度。** Cherry Studio/Cindy 改用後端詳情的「匯入供應商」，需用戶端再次確認。

## 重要行為與限制

- 未安裝工具不寫入；不相容協定會跳過。Key 可停用健康監控，並以手動模型清單取代自動探索；探索失敗保留舊清單，成功空清單則清空。
- 顯示別名不改真實模型 ID；請求標頭範本匯入保留既有值，覆寫需明確選擇。
- 閘道只在輸出前依規則重試；跨協定串流會緩衝並重建，並非原生逐 Token 透傳。
- 網頁不執行模型工具呼叫；作品預覽使用受限 sandbox。對話歷史存於瀏覽器，可手動備份/還原。
- 停止影片輪詢不會撤銷供應商工作。媒體及用戶端真實相容性仍須另外驗證。
- [定時圖片生成任務](docs/scheduled-tasks.md)：名稱、供應商/Key/模型、單次/每天/間隔排程、伺服器儲存目錄選擇及執行歷史。預設停用，啟用或立即執行須確認費用。
- 登入身分與 API Key 分開；帳號池/輪替提供預覽，不代表自動 OAuth 閘道調度已啟用。
- Cherry Studio 每次匯入一種相容協定，不支援保留自訂 Header 的 Key；Cindy 保留相容端點、模型/別名及標頭，連結過長可匯出完整檔案。**匯入連結/檔案含明文 Key，Base64 不是加密，不可分享。** 真實 OS scheme 與最終用戶端匯入尚非隔離測試可證明。
- 簽到擴充功能從 `chrome://extensions` 載入 `browser-extension/`，重新整理 AI Switch 並明確授權網站。沿用目前 Chrome 登入，不啟動獨立 profile、不繞過 CAPTCHA；不等於多組帳號密碼管理器。真實網站仍需使用者驗收。

主要工具含 OpenClaw、OpenCode、Codex CLI、Claude Code、Aider、Cline、Continue、Hermes、Qwen Code、Kimi Code、Goose、Grok、Copilot CLI、WorkBuddy Code CLI、Pi、Oh My Pi、Factory Droid、Kilo、Crush。產品專用適配器另有限制；註冊不等於支援所有模式或原生工作階段採集。

## 安全與資料

- 預設只監聽 `127.0.0.1:8787`；對外監聽預設需要管理權杖，遠端部署需可信網路與 HTTPS。管理權杖不同於下游 Key。
- 主設定/KV 在 `~/.ai-switch/ai-switch.db`；升級前備份整個目錄，舊 JSON 可能遷移，不要只備份 `data.json`。
- 資料庫、工具設定、對話歷史、匯出檔與連結都可能含敏感資料。靜態加密不保護明文匯出或工具原生憑證檔。
- **已知安全限制**：舊供應商探測 session 仍停用 TLS 憑證驗證（[issue #11](https://github.com/kingkate2009-droid/ai-switch/issues/11)）；本版不宣稱已修復，部分舊適配器原子寫入/損毀設定處理問題亦仍開放。
- 費用估算不是帳單；快取費率未知時顯示未計價 Token。品質診斷會發真實請求，不是官方排行榜。
- 不啟動健康/圖片任務排程的本機檢查可用 `AI_SWITCH_NO_SCHEDULER=1 AI_SWITCH_NO_TASK_SCHEDULER=1 python run.py`，不改持久監控或任務設定。

## 介面範例

舊版隔離展示、使用虛構資料，並非新版實機或真實供應商驗收證據。

<p align="center"><img src="docs/screenshots/01-dashboard.png" alt="虛構資料儀表板" width="820"></p>

## 文件與開發

[快速入門](docs/quickstart.md) · [後端差異](docs/backends.md) · [桌面匯入](docs/desktop-client-imports.md) · [智慧閘道](docs/smart-gateway.md) · [對話](docs/chat.md) · [監控 API](docs/monitoring-center.md) · [帳號切換](docs/account-switching.md) · [OAuth 契約](docs/account-oauth-gateway-contracts.md) · [品質檢測](docs/model-quality.md) · [能力目錄](docs/model-capabilities.md) · [相容證據](docs/provider-compatibility-matrix.md) · [原版 Skill](docs/original-skill-library.md) · [SQLite](docs/sqlite-storage.md) · [擴充功能](browser-extension/README.md)

```bash
python -m pip install -r requirements-dev.txt
python scripts/check.py
```

需 Node.js 進行 JavaScript 檢查；瀏覽器測試另需 Playwright/瀏覽器（`requirements-browser.txt`）。測試使用隔離 HOME、mock/loopback 並封鎖非本機網路；部分瀏覽器測試可能因缺少執行環境跳過。通過不代表真實供應商或所有用戶端驗收完成。

Python + Flask · 原生 JavaScript · SQLite。主專案 [Apache 2.0](LICENSE)，第三方資源保留原授權。
