# 職安填報系統 + 戰情儀表板

把現行紙本的「每日協議、巡視及處理紀錄表」與 28 張「自主檢查表」搬到手機網頁上填寫，
現場填完即時進資料庫、即時上戰情儀表板，並自動產生 PDF 存查。
設備廠商依本系統定義的 API 格式推資料進來，資料庫留在公司自己手上，
不被任何單一廠商綁定。

**工地用手機填**

| 首頁 | 逐項檢查 | 簽核 | 回報改善 |
|---|---|---|---|
| <img src="docs/畫面/手機_首頁.png" width="190" alt="手機首頁：填報、現場監控入口"> | <img src="docs/畫面/手機_逐項檢查.png" width="190" alt="自主檢查表逐項點合格、不合格、不適用"> | <img src="docs/畫面/手機_簽核.png" width="190" alt="每一格由本人簽名，可換裝置接續"> | <img src="docs/畫面/手機_缺失改善.png" width="190" alt="缺失回報改善：照片與說明"> |

**辦公室看工地看板**

<p align="center"><img src="docs/畫面/看板.png" width="860" alt="工地看板：環境、作業危害、出工、監視器初判、缺失提醒"></p>

畫面為本機測試環境、示範資料；監視器畫面是手繪示意圖。更多畫面在 [docs/畫面](docs/畫面/)，架構圖在 [docs/架構圖](docs/架構圖/)。

---

## 目錄結構

```
safety-ops/
├─ frontend/          前端　純靜態網頁，無框架、無 CDN
│  ├─ index.html      登入
│  ├─ home.html       首頁
│  ├─ fill.html       自主檢查表填報（28 種）
│  ├─ coord.html      每日協議、巡視及處理紀錄表
│  ├─ findings.html   缺失清單／複驗
│  ├─ dashboard.html  工地看板（五區塊）
│  ├─ cctv-hazards.html  監視器（判讀結果、危害框、查核單）
│  ├─ admin.html      系統管理（工地／廠商／密碼）
│  ├─ brand.css       設計權杖（色階、字級、間距、陰影、動態）
│  ├─ style.css       元件樣式，只消費權杖
│  ├─ common.js       共用工具（品牌、簽名板、工地選單）
│  ├─ assets/         建築線條框景 SVG
│  └─ fonts/          保留資料夾（網頁走系統字體，見該資料夾 README）
│
├─ backend/           後端
│  ├─ cloud/          雲端版　Netlify Functions（TypeScript）
│  │  ├─ functions/api.mts   單一函式處理所有 /api/*
│  │  ├─ lib/auth.ts         密碼驗證與 session
│  │  ├─ lib/pdf.ts          PDF 產出
│  │  └─ assets/fonts/       PDF 用中文字型（Noto Sans TC, OFL）
│  ├─ onprem/         內網版　FastAPI + SQL Server
│  │  ├─ app/                與雲端版共用同一套資料模型與 API 契約
│  │  ├─ collectors/         資料收集程式（氣象站、人臉、表單同步…）
│  │  ├─ requirements*.txt
│  │  └─ Dockerfile
│  ├─ tools/          建置、匯入與維運腳本（含工地檢視器打包）
│  ├─ scripts/        工作排程進入點與主機安裝腳本
│  └─ data/           表單定義（forms.json）與本機主檔（*.local.*，不進版控）
│
├─ netlify/database/migrations/   資料表定義與種子資料
│      ※ Netlify 規定的固定路徑，因此未併入 backend/
│
├─ docs/             文件
│  ├─ README.md            系統說明（本檔的完整版）
│  ├─ 專案結構.md           檔案地圖
│  ├─ 地端戰情室.md         中央主機安裝與各部分狀態
│  ├─ 工地檢視器.md         工地免安裝包與需要申請的權限
│  ├─ DEPLOY.md            部署指南
│  ├─ API_SPEC.md          給設備廠商的串接規格
│  ├─ 新工地串接開辦.md     新工地要準備什麼、怎麼加入
│  ├─ 監視器危害辨識.md     截圖、判讀、現場查核
│  ├─ 資訊處部署手冊.md     內網主機安裝與改版
│  ├─ 畫面/                系統畫面與圖解（示範資料）
│  ├─ 架構圖/              六張架構圖與 drawio 原始檔
│  └─ DEIDENTIFICATION.md  去識別化規範與變更紀錄
│
├─ .githooks/pre-commit    commit 前自動執行去識別化掃描
├─ netlify.toml            Netlify 建置與函式設定
└─ package.json            雲端版相依套件
```

**為什麼有兩份後端**：雲端試辦跑在 Netlify（Functions 只支援 TypeScript），
公司內網最終要跑在 SQL Server 上（既有環境）。兩者共用同一套資料模型與 API 契約，
改動 API 行為時兩邊都要改。

---

## 快速開始

| 目的 | 指令 |
|---|---|
| 部署到雲端 | 見 [docs/DEPLOY.md](docs/DEPLOY.md) |
| 本機跑內網版 | `pip install -r backend/onprem/requirements-mssql.txt`　`python backend/tools/create_db.py`　`python -m app.seed --demo`（於 `backend/onprem/` 下）|
| 建置前端 | `python backend/tools/build_frontend.py` |
| 重新產生表單定義 | `python backend/tools/extract_forms.py <docx>` |
| 重新產生 migration | `python backend/tools/gen_migrations.py` |
| 匯入工地主檔 | `BASE=<網址> python backend/tools/import_sites.py` |
| 端到端測試（內網版驗收） | 先開測試站 `backend\scriptsun_test_server.cmd 8010`，再 `python backend/tools/e2e_onprem.py`（會清空 `SafetyOps_Test`） |

---

## 推送前必讀

本 repo 為**公開**。任何進版控的內容都不得含真實人名、廠商名、工地名。
真實資料只存在於部署後的站台與本機的 `*.local.json`。

```bash
git config core.hooksPath .githooks     # clone 後執行一次
python backend/tools/deidentify.py --check
```

完整規範見 **[docs/DEIDENTIFICATION.md](docs/DEIDENTIFICATION.md)**。

詳細說明請看 **[docs/README.md](docs/README.md)**。
