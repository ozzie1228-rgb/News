# 產業輿情研析與預警平台

GitHub Actions 每 30 分鐘自動抓取國內外產經新聞（RSS／API／Google News），計算議題熱度、72 小時預估與內外立場落差，並部署為 GitHub Pages 網站。

```
index.html                       前端平台（單一檔案）
scripts/fetch_intel.py           抓取與研析程式
config/sources.json              情資來源清單（RSS / API）
config/taxonomy.json             15 大產業分類、風險與立場詞典
config/analysis.json             分析師研判與因應對策（選填）
data/keywords.json               追蹤關鍵字（＝監測議題）
data/archive.json                14 日歷史（自動產生）
data/intel_latest.json           前端讀取的資料（自動產生）
.github/workflows/update-intel.yml  排程
```

## 一、首次部署（約 10 分鐘）

1. **建立儲存庫**：在 GitHub 按 **New repository**，命名如 `industry-intel`，選 **Private** 或 Public（見第五節的可見性說明），不要勾選任何初始檔案。
2. **上傳檔案**：解壓本套件，在新儲存庫頁面按 **uploading an existing file**，把資料夾內**所有內容**（含 `.github` 資料夾）拖曳上傳，按 **Commit changes**。
   - 若瀏覽器沒有帶上 `.github` 隱藏資料夾，改用：**Add file → Create new file**，檔名輸入 `.github/workflows/update-intel.yml`，貼上該檔內容後提交。
   - 或使用指令：
     ```bash
     cd intel-site
     git init -b main && git add . && git commit -m "init"
     git remote add origin https://github.com/<帳號>/industry-intel.git
     git push -u origin main
     ```
3. **開啟 Actions 寫入權限**：**Settings → Actions → General → Workflow permissions** 選 **Read and write permissions** → Save。
4. **開啟 Pages**：**Settings → Pages → Build and deployment → Source** 選 **GitHub Actions**。
5. **首次執行**：**Actions** 頁籤 → 左側 **抓取產業輿情並部署** → **Run workflow**。約 1–3 分鐘完成，執行結果頁會顯示網站網址（`https://<帳號>.github.io/industry-intel/`）。

之後每 30 分鐘自動更新一次；網頁左下角「自動更新」會定時重新讀取，新進情資與新觸發的預警會亮起並可發送桌面通知。

## 二、日常維護

| 要做的事 | 做法 |
|---|---|
| 新增／修改追蹤議題 | 在網頁「追蹤關鍵字設定」編輯 → 「匯出 keywords.json」→ 到儲存庫 `data/keywords.json` 按鉛筆圖示（或上傳覆蓋）提交。提交後會自動重跑一次。 |
| 調整議題影響分數 | `data/keywords.json` 每筆可加 `"impact": 0–100`（矩陣縱軸）、`"heatThreshold"`（警戒門檻，預設 70）、`"heatScale"`（熱度換算，預設 6 則／日≈63 分）。 |
| 填寫研判與因應對策 | 編輯 `config/analysis.json`，以關鍵字 id 為鍵填 `diagnosis`、`blindSpot`、`strategicImplication`、`triggers`、`actions`。 |
| 新增新聞來源 | `config/sources.json` 的 `feeds` 加一筆 `{ "name", "type": "rss", "region": "intl|domestic|social", "url" }`。 |
| 調整產業分類或風險詞 | `config/taxonomy.json`。 |
| 檢查來源是否失效 | 網頁左下「本次抓取 x/y 正常」，滑鼠移上去可看失敗原因；或看 Actions 執行紀錄。 |
| 處理狀態與內部備註 | 存在各使用者瀏覽器（不會上傳）；需留存時請匯出研析簡報 .md。 |

## 三、運作邏輯

- **蒐集**：`config/sources.json` 的 RSS／API，加上每個啟用中的關鍵字自動向 Google News 查詢中文（台灣）與英文報導，回溯 3 日。
- **整理**：網址正規化與標題比對去重；依 `taxonomy.json` 分類 15 大產業（無法歸類的一般新聞會略過）；以詞典規則初判風險等級與立場；來源依名單區分外媒／國內／社群。
- **議題**：每個追蹤關鍵字＝一個議題。熱度指數 = `100 × (1 − e^(−當日篇數/heatScale))`；聲量增速 = 近 3 日對前 3 日篇數變化；72H 預估 = 近 4 日線性趨勢阻尼外推，並依殘差給出區間；立場分歧 = 外媒與國內平均立場差距。
- **預警**：網頁依規則判定——熱度已破／預估 72H 內破門檻、內外分歧 ≥ 65、關鍵字當日命中 ≥ 門檻、更新後新進高風險情資。

## 四、已知限制

- 立場與風險為**詞典規則初判**，適合排序與示警，不取代人工閱讀；簡報與畫面均已註明。
- GitHub 排程為盡力執行，尖峰時段可能延遲數分鐘至數十分鐘。網頁在資料超過 6 小時未更新時會顯示「逾時」警示。
- PTT、Dcard 的 robots.txt 禁止爬蟲，預設不納入社群來源；CNBC 等站偶爾會拒絕自動化請求，失敗會記錄於來源狀態，不影響其他來源。
- Google News 連結為轉址連結，點擊後會導向原始報導。

## 五、可見性與資安

- GitHub Pages 網站**對外公開**（即使儲存庫為 Private；僅 GitHub Enterprise Cloud 可限制存取）。網站內容為公開新聞與 `config/analysis.json` 的研判文字——**若研判屬內部資訊，請勿寫入 analysis.json**，改記在網頁的「內部研判備註」（只存在本機瀏覽器）。
- 需內部存取控制時，可將 `_site` 改部署到機關內網主機，或改用 Cloudflare Pages + Cloudflare Access 等有登入保護的服務。

## 六、本機測試

```bash
pip install -r requirements.txt
python scripts/fetch_intel.py          # 產生 data/intel_latest.json
python -m http.server 8000             # 瀏覽 http://localhost:8000
```
