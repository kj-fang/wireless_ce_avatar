# IntelAvatar 架構導讀（第 1–3 節）

> 標記說明：✅ = 已直接讀原始碼確認；🔍 = 依命名、註解或片段推論。
> 第 4–6 節（關鍵類別、架構圖、學習路徑）尚未撰寫。

---

## 1. 專案概觀

### 1.1 主要用途

✅ [README.md](../README.md)：*"Wireless CE log analysis and troubleshooting tool"*。這是 Intel 無線（Wi‑Fi / Bluetooth）客戶工程（CE）團隊用來分析客戶案件 log、協助排除問題的桌面工具。

| 能力 | 說明 |
|---|---|
| IPS 案件處理 | 輸入 IPS（Salesforce）case number，抓取案件資訊和附件，再自動下載、解壓 |
| ETL / Log 解碼 | 把 Windows `.etl`（Wi‑Fi WPP、BT HCI、FW）解碼成文字 log |
| AI Log 分析 Agent | 用 LLM 加上「skills（YAML 定義的工具）」分析 Wi‑Fi、BT、Linux log，以多輪對話呈現 |
| 專項分析 | BSOD dump 送到 PotatoFarm、Sleep Study／Modern Standby（`nw_analysis`）、Event Log |
| Beacon（Handsfree） | ✅ 自動分析 IPS 案件、產生回覆草稿，經人工審核後再貼回 IPS（[services/handsfree/__init__.py](../services/handsfree/__init__.py)） |
| ACE | ✅ **Agentic Context Engineering**（見 [ACE.txt](../ACE.txt) 論文、[services/ace/roles.py](../services/ace/roles.py) 的 `Reflector` / `Curator`），讓 Agent 的 playbook 依執行回饋自我演進 |

### 1.2 技術棧

| 類別 | 技術 | 依據 |
|---|---|---|
| 語言 | Python（後端）、原生 JavaScript、HTML、CSS（前端） | ✅ |
| Web 框架 | Flask 3.1、Flask‑SocketIO（`async_mode='threading'`）、Flask‑Session（filesystem） | ✅ [app.py](../app.py) `create_app()` |
| UI 外殼 | Selenium 啟動一個**有視窗的** Chrome 當作 App 視窗 | ✅ [services/driver_manage_service.py](../services/driver_manage_service.py) `open_browser()` |
| 爬取／下載 | Selenium **headless** Chrome，用於 IPS SSO 和附件下載 | ✅ `create_download_driver(headless=True)` |
| LLM | `openai`、`anthropic` SDK；透過 gnaigpt gateway，搭配 token pool 做 failover | ✅ [configs/set_up_app.py](../configs/set_up_app.py) `configure_llm_personal_token()` |
| 資料來源 | Salesforce/IPS、Snowflake、公司 SMB 網路分享（skills、keys、feedback） | ✅ `_prewarm_connections()` |
| Windows 整合 | pywin32、pystray（系統匣）、SendTo 捷徑、Startup 捷徑、ctypes | ✅ |
| 封裝 | PyInstaller（[IntelAvatar.spec](../IntelAvatar.spec)）、[build_with_version.ps1](../build_with_version.ps1) | ✅ |
| 外部執行檔 | `UnRAR.exe`、`tracefmt.exe`、`DDDPlayer.exe`、`TextAnalysisTool.NET.exe`、BT CLI decoder | ✅ / 🔍 |
| 測試 | 標準庫 `unittest` 加上 `MagicMock`；Handsfree 另有 `smoke.py` | ✅ |

> **關鍵觀念：** 這不是部署在伺服器上的網站，而是一支「**本機 Flask server 加上 Selenium 控制的 Chrome 視窗**」組成的桌面應用程式。

---

## 2. 架構與專案結構

### 2.1 整體架構

```
┌───────────────────────────────────────────────────────────────┐
│ Presentation：Chrome（由 DriverManager 開啟）                  │
│   templates/*.html + static/js（原生 JS）                      │
│   ↕ HTTP (fetch/form/SSE)      ↕ Socket.IO (/progress …)      │
├───────────────────────────────────────────────────────────────┤
│ Routing 層：blueprints/<feature>/*_routes.py                  │
├───────────────────────────────────────────────────────────────┤
│ Service 層：services/*                                         │
├───────────────────────────────────────────────────────────────┤
│ Utils / 外部：utils/*、外部 exe、IPS、Snowflake、LLM API、SMB  │
└───────────────────────────────────────────────────────────────┘
   橫切：configs/global_configs.py → app_config（全域 singleton）
         models/models.py → CaseContext（session ⇄ dataclass）
```

### 2.2 頂層資料夾

| 路徑 | 職責 |
|---|---|
| [app.py](../app.py) | 進入點：參數解析、單一執行個體控制、埠號決策、`create_app()`、啟動 server 和瀏覽器 |
| [tray_manager.py](../tray_manager.py) | 以 `--tray-mode` 啟動的獨立行程，負責系統匣圖示 |
| `blueprints/` | 14 個功能 Blueprint（HTTP / Socket.IO 路由層） |
| `services/` | 商業邏輯核心 |
| `configs/` | 全域設定、啟動初始化、路徑、版本、LLM 計價、Chatbot UI 設定 |
| `models/` | `CaseContext` dataclass |
| `utils/` | 附件下載與解壓、ETL 工具、時間格式偵測、skills YAML 同步等 |
| `templates/`、`static/` | Jinja2 模板 + 原生 JS |
| `tools/` | Beacon server / client 啟動腳本、模擬器、封裝輔助 |
| `unit_tests/`、`docs/` | Blueprint 層單元測試、各 Blueprint 分析文件 |

### 2.3 Blueprint

| Blueprint | 職責 | 主要檔案 |
|---|---|---|
| `main_bp` | 首頁、case 輸入、選附件、下載結果頁 | [main_routes.py](../blueprints/main/main_routes.py) |
| `download_bp` | 附件下載（Socket.IO 進度、取消） | [download_routes.py](../blueprints/download/download_routes.py) |
| `analysis_etl_bp` | Wi‑Fi / BT ETL 分析分派、非同步 FW 分析 | [analysis_etl_routes.py](../blueprints/analysis_etl/analysis_etl_routes.py) |
| `automation_bp` | 一鍵跑最新 ETL | [automation_routes.py](../blueprints/automation/automation_routes.py) |
| `log_parser_bp` | 本機或 SendTo 上傳、解析 | [log_parser_routes.py](../blueprints/log_parser/log_parser_routes.py) |
| `log_chatbot_bp` / `bt_chatbot_bp` / `linux_chatbot_bp` | 三種 AI Agent 聊天，共用同一個路由模組 | [chatbot_routes.py](../blueprints/chatbot/chatbot_routes.py) |
| `nw_analysis_bp` | Network Experience / Sleep Study 分析 | [nw_analysis_routes.py](../blueprints/nw_analysis/nw_analysis_routes.py) |
| `llm_bp` | AI 案件摘要和分類、personal token | [llm_routes.py](../blueprints/llm/llm_routes.py) |
| `bsod_bp` | BSOD dump 送到 PotatoFarm | [bsod.py](../blueprints/bsod/bsod.py) |
| `feedback_bp` | 👍/👎 與 skill 回饋 | [feedback_routes.py](../blueprints/feedback/feedback_routes.py) |
| `handsfree_bp` | Beacon 執行控制、草稿審核佇列 | [handsfree_routes.py](../blueprints/handsfree/handsfree_routes.py) |
| `check_ips_bp` | IPS case number 查詢與驗證 | [blueprints/check_ips/](../blueprints/check_ips/) |

> [architecture_and_unit_test_guide.md](architecture_and_unit_test_guide.md) 寫的是 12 個 Blueprint，實際已經有 14 個。

### 2.4 Service 層

| 檔案 / 資料夾 | 職責 |
|---|---|
| `driver_manage_service.py` | `DriverManager`：ChromeDriver 管理、`run_driver()`、`create_download_driver()` |
| `llm_service.py` | `LLM_helper`：OpenAI / Anthropic 包裝、token pool |
| `case_info_service.py` | `CaseService`：Snowflake 加上 Salesforce VF session 取得案件資料 |
| `snowflake_service.py`、`check_ips_service.py` | Snowflake 連線、IPS case 驗證與綁定 |
| `analysis_service_wifi/bt/fw.py` | 各 radio 解碼後分析（背景 thread） |
| `feedback_service.py`、`gather_service.py`、`history_service.py` | 回饋、使用量分析、對話歷史 |
| `services/chatbot/` | Agent 引擎：`WifiLogAgentSystem`、`BtLogAgentSystem`、`LinuxLogAgentSystem`、`NwAnalysisAgentSystem`、`ConversationMixin`、`job_runtime` |
| `services/ace/` | `AceRunner`、`Reflector` / `Curator`、playbook 同步 |
| `services/handsfree/` | Beacon：`runner.py`、`orchestrator.py`、`queue.py`、`composer.py`、`case_reader.py`、`checklist.py`、`ips_client.py`、`scheduler.py`、`smoke.py` |
| `services/etl_parser/` | `wpp_ddd_parser.py`、`bt_parser.py`、`fw_parser.py` 與外部 exe |

### 2.5 Configs 與 Models

- `app_config`（[global_configs.py](../configs/global_configs.py)）：全域 singleton，保存 `socketio`、`driver_manager`、`llm_helper`、各 Agent、`sendto_token`、`silent_mode`、`handsfree_role`、`download_results` 等。**幾乎所有模組都透過它取得依賴。**
- `set_up(socketio)`（[set_up_app.py](../configs/set_up_app.py)）：建立 LLM_helper、載入 skills、建立各 Agent 並掛上 ACE，網路預熱則放在背景執行。
- `CaseContext`（[models.py](../models/models.py)）：用 `to_session()` / `from_session()` 轉換；大型欄位寫入 sidecar JSON。

### 2.6 元件互動

```mermaid
flowchart LR
    subgraph Proc1["Python 主行程 (app.py)"]
        BP[blueprints/*] -->|呼叫| SV[services/*]
        BP -.讀寫.-> SESS[(Flask Session)]
        BP & SV -.取得依賴.-> CFG[app_config singleton]
        SV --> UT[utils/*]
        DM[DriverManager] -->|socketio.run| BP
    end
    Chrome[主 Chrome 視窗] <-->|HTTP / Socket.IO / SSE| BP
    DM -->|Selenium 開啟| Chrome
    SV -->|headless Chrome| IPS[(IPS / Salesforce)]
    SV --> LLM[(LLM API via gnaigpt)]
    SV --> SF[(Snowflake)]
    SV --> SMB[(SMB 分享)]
    SV --> EXE[外部 exe]
    Tray[tray_manager.py 獨立行程] -.-> Proc1
```

---

## 3. 執行流程

### 3.1 進入點

| 進入點 | 走向 |
|---|---|
| 一般啟動 | `app.py __main__` → 完整啟動流程 |
| `--tray-mode` | `TrayManager().run()` |
| SendTo（`input_paths` + `--sendto-token`） | 有既有執行個體就交給它處理後退出；否則起始頁改為 `/log_parser/open_local_analysis` |
| `--handsfree` / `--handsfree-role server` | 起始頁改為 `/handsfree/` |
| 無 UI 的 CLI | `tools/handsfree_sim.py`、`services/handsfree/cli.py`、`services/ace/cli.py` |

### 3.2 啟動流程

**A. `app.py __main__`**

1. 把 stdout 設成 UTF‑8，`setup_file_logging()`。
2. `argparse` 解析參數；決定 Beacon 角色（CLI → 環境變數 → `bundled_role()` → `client`）。
3. 在 `create_app()` 之前設定 `app_config.silent_mode`、`handsfree_role`。
4. 單一執行個體控制：`check_already_running()` → `_reuse_existing_avatar()`；`acquire_app_start_lock()`。
5. 建立捷徑：`ensure_startup_shortcut()`、`ensure_sendto_shortcut()`、`ensure_tray_manager()`。
6. 決定埠號：預設 48596（會持久化）；被其他程式佔用就換埠號並保存。
7. `register_instance(port)` → `create_app()` → `set_up(socketio)` → 重建 `startup_path` → `run_driver()`。

**B. `set_up()`**

| 順序 | 動作 | 同步 / 背景 |
|---|---|---|
| 1 | 初始化目錄 | 同步 |
| 2 | `feedback_service.prewarm()` | 同步 |
| 3 | 載入 `keys.py` | 同步 |
| 4 | 建立唯一的 `DriverManager` | 同步 |
| 5 | `_prewarm_connections()`（Snowflake、Salesforce SSO） | 背景 |
| 6 | `speclets_utils.refresh_and_load()` | 背景 |
| 7 | `_sync_ace_playbooks()` | 背景 |
| 8 | 建立 `LLM_helper` 並設定 token pool | 同步 |
| 9 | 載入 Wi‑Fi skills YAML | 同步 |
| 10 | 建立 `WifiLogAgentSystem` 和 ACE；BT（`bt_skills` + bt ACE namespace）、Linux、NW Agent | 同步 |

**C. `run_driver()`**：`Timer(1.5, open_browser)` 開啟有視窗的 Chrome；主 thread 執行 `socketio.run()`。

### 3.3 流程 A：IPS case → AI 分析報告（Wi‑Fi）

1. **輸入 case**：`POST /` → `handle_case_submission()`
   - `normalise_ips()` 補零
   - `CaseService.process_case()`：Snowflake 取欄位和 comments，Salesforce VF 補附件
   - 寫入 `session["case_context"]`，重導到 `/select_attachments`
2. **選附件**：選擇結果存入 `session['selected_files']`，重導到 `/download_attachments`。
3. **下載**：前端 `emit('start_download')`（`/progress`）→ `handle_start_download()` → `Thread(background_download)`
   - `run_dload_threads` 下載、`process_single_zip` 解壓分類
   - `app_config.set_download_results()` 保存結果
   - `emit('all_attachments_download_done')`
4. **結果頁 → 解碼**：`GET /analysis_etl/process_etl_path` → `WiFiAnalysisService.analyze()`（背景 thread）→ `wpp_ddd_parser_run()` 產生 `<etl>.log`，並 emit `wpp_log` / `wpp_error` / `wpp_complete`（`/wpp_progress`）。
5. **準備 Agent**：前端 `handleWppComplete()` → `POST /log_chatbot/prepare`
   - 推算 `log_path`
   - `_extract_issue_context()`
   - `prime_with_context()`
   - 跳轉到 `/log_chatbot/?auto_run=analyze_all`
6. **AI 分析**：`POST /log_chatbot/chat`
   - IPS 閘門（HTTP 428）
   - `chat_jobs.start_job()`，啟動 `Thread(run_chat_with_tools)`
   - 以 SSE 串流 `_job_sse(job)` 回傳
   - `agent.chat()` → `_chat_with_tools()` ReAct 迴圈：`client.chat.completions.create(tools=...)` → `fetch_filtered_logs` / `submit_final_report` …
   - 結束後：`gather_service.record_usage` → `feedback_service.record_turn` → `history_service.record_turn` → `finish_job`
7. **回饋**：`feedback_bp` → `feedback_service`；ACE 依回饋更新 playbook。

### 3.4 流程 B：SendTo / 本機檔案

`open_local_analysis()` 依序做以下檢查與動作：
1. 只接受 localhost，並用 `hmac.compare_digest` 驗證 token。
2. 檢查副檔名白名單。
3. 寫入 `session['sendto_pending_path']`。
4. 嘗試用 `derive_ips_from_path` 從路徑推出 case number。
5. render `sendto_transmission.html`。

接著前端送出 `start_sendto`（`/sendto-progress`），由 `_process_local_analysis()` 處理後進入 Chatbot。細節請看 [IPS_CASE_NUMBER_FLOW.md](../IPS_CASE_NUMBER_FLOW.md)。

### 3.5 資料流

| 資料 | 存放位置 | 通道 |
|---|---|---|
| `CaseContext` | Flask session + sidecar JSON | HTTP + session |
| `selected_files` | session | session |
| 下載結果 | `app_config.download_results[case_nbr]` | 全域 singleton |
| 解碼進度 | — | Socket.IO `/progress`、`/wpp_progress`、`/sendto-progress` |
| `.log` 檔 | 磁碟 | 檔案系統 |
| Agent 實例 | `session_agents[sid]`；執行中改由 `chat_jobs` 持有 | 記憶體 |
| 推理步驟和報告 | `ChatJob` → history JSON | SSE |
| skills、playbook | SMB → 本機快取 | 檔案系統 |
| token 過期通知 | `personal_token_expired_pending` | Socket.IO `/api_key_error` |

### 設計重點

1. 三種狀態容器並存：session（每位使用者）、`app_config`（整個行程）、磁碟。
2. 長時間任務一律「先回應、再背景執行」，進度用 Socket.IO / SSE 推送。
3. 管線型任務用 Socket.IO，AI 對話用 SSE（可重播、可重連）。
4. IPS 閘門（HTTP 428）貫穿所有進入點。
