# 產業輿情研析與預警平台

GitHub Actions 定時抓取國內外產經新聞、官方公告（美國聯邦公報 BIS／USTR／ITA）與 Google News，
針對 58 個關鍵科技產業與國際議題計算熱度、72 小時預估、內外立場落差，
並為**每個議題與每則重點新聞**自動產生早期預警指標與因應對策，部署為 GitHub Pages 網站。

```
index.html                          前端平台（單一檔案）
scripts/fetch_intel.py              抓取與研析程式（主程式）
scripts/enrich.py                   摘要補全（Google News 解碼、原文導言擷取）
scripts/sourcing.py                 來源判讀、關鍵字排除詞、同一事件歸併
scripts/priority.py                 重要性評分與十大要聞選取
config/sources.json                 情資來源（RSS／API／官方公報）
config/source_registry.json         來源登錄表：地區（台灣／陸港／國際／社群自媒體）與可信度 A/B/C
config/taxonomy.json                15 大產業分類、風險與立場詞典
config/playbooks.json               11 類議題的早期預警指標與因應範本（可依權責修改）
config/analysis.json                分析師研判（選填，優先於系統建議）
data/keywords.json                  追蹤議題詞庫（58 個，9 大分組）
.github/workflows/update-intel.yml  排程與部署
```
歷史資料（14 日）存放於自動建立的 `intel-data` 分支，不再寫入 main。

---

## 一、更新既有網站（已部署過者）

在儲存庫首頁按 **Add file → Upload files**，把本套件內下列檔案拖入覆蓋，按 **Commit changes**：

- `index.html`、`README.md`
- `scripts/fetch_intel.py`
- `config/` 資料夾內 4 個檔（sources、taxonomy、playbooks、analysis）
- `data/keywords.json`
- `.github/workflows/update-intel.yml`（若拖曳時沒帶上 `.github`，請開啟該檔按鉛筆圖示，整段貼上新內容）

**請一次上傳全部檔案**（同一個 commit）。上傳後會自動執行一次；到 **Actions** 頁籤確認出現綠色勾勾即可。
首次執行會自動建立 `intel-data` 分支並沿用 main 既有的歷史資料。

## 二、首次部署（新儲存庫）

1. 建立儲存庫並上傳全部檔案（含 `.github` 資料夾）。
2. **Settings → Actions → General → Workflow permissions** 選 **Read and write permissions** → Save。
3. **Settings → Pages → Build and deployment → Source** 選 **GitHub Actions**。
4. **Actions → 抓取產業輿情並部署 → Run workflow**。

## 三、可靠排程（強烈建議設定）

GitHub 內建排程屬「盡力執行」，高負載時會延遲甚至略過（本儲存庫實測設定每 30 分鐘、實際約每 4–11 小時才執行一次；現已改為每 10 分鐘一個觸發點以提高次數，但仍無保證）。
要做到即時預警，請用免費的外部排程服務定時呼叫：

**1. 建立只能觸發本儲存庫 Actions 的權杖**
1. GitHub 右上角頭像 → **Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token**
2. Token name：`intel-trigger`；Expiration：選 1 年（到期前記得更新）
3. **Repository access** → **Only select repositories** → 選 `News`
4. **Permissions → Repository permissions → Actions** → **Read and write**（其他維持 No access）
5. 按 **Generate token**，複製 `github_pat_…` 開頭的字串（只會顯示一次）

**2. 在 cron-job.org 設定排程**
1. 到 https://cron-job.org 註冊並登入 → **CREATE CRONJOB**
2. **URL**：`https://api.github.com/repos/ozzie1228-rgb/News/actions/workflows/update-intel.yml/dispatches`
3. **Execution schedule**：Every 30 minutes
4. **ADVANCED** 分頁：
   - Request method：**POST**
   - Headers 新增三筆：
     - `Accept` = `application/vnd.github+json`
     - `Authorization` = `Bearer github_pat_…（上一步的權杖）`
     - `X-GitHub-Api-Version` = `2022-11-28`
   - Request body：`{"ref":"main"}`
5. 儲存後按 **TEST RUN**，回應 **204** 即成功，GitHub Actions 頁籤會出現一次新的執行。

> 權杖只授權「觸發本儲存庫的 Actions」，外洩時影響有限；仍請勿貼到公開位置，必要時可在 GitHub 立即撤銷。

## 四、日常維護

| 要做的事 | 做法 |
|---|---|
| 新增／修改追蹤議題 | 網頁「追蹤關鍵字設定」編輯 → 匯出 keywords.json → 覆蓋儲存庫 `data/keywords.json`。每筆可設 `group`（分組）、`impact`（產業影響 0–100）、`threshold`（關鍵字當日預警篇數）、`heatThreshold`（熱度警戒，預設 70）。 |
| 調整因應對策範本 | `config/playbooks.json`：依議題類型修改 `triggers`（早期預警指標）與 `actions`（期限／權責單位／任務）。 |
| 針對單一議題寫研判 | `config/analysis.json`，以關鍵字 id（如 `KW-24`）為鍵；填寫者優先顯示，前台標示「分析師研判」。 |
| 新增來源 | `config/sources.json` 的 `feeds` 加一筆。 |
| 調整來源地區或可信度 | `config/source_registry.json`：把媒體名稱或網域加到對應的地區／等級清單。未登錄的來源預設為 B 級，地區依網域（.tw／.cn／.hk）或查詢語言判定。 |
| 排除誤判 | 關鍵字可設 `exclude`（排除詞），含任一排除詞的報導不計入該議題；網頁編輯關鍵字時也可直接填寫。 |
| 檢查來源 | 網頁左下「本次抓取 x/y 正常」（滑鼠移上看失敗原因），或 Actions 執行紀錄。 |

## 五、運作邏輯

- **蒐集**：固定來源（中央社、鉅亨網、科技新報、iThome、CIO Taiwan、CNBC、TechCrunch、The Verge）＋美國聯邦公報官方公告＋每個追蹤議題的 Google News 中英文查詢（分兩批輪詢；影響分數 ≥ 90 與新議題每次都查）。
- **議題類型**：依報導內容判定出口管制、關稅、供應鏈、能源碳成本、資安、法規、地緣政治、技術路線、市場需求、總經金融、政策補助 11 類，帶出對應的早期預警指標與分期因應對策；無法歸類的高風險報導套用一般監測範本。
- **熱度與風險**：熱度依每日篇數換算，累積 4 日以上資料後改以議題自身常態量為基準（避免熱門議題永遠滿格）。**高風險**需熱度破門檻且有實質訊號（高風險報導占比 ≥ 40%、官方公告、或急升且帶風險訊號）；單純聲量增加列為「警戒」。
- **新興議題**：近 3 日未命中任何追蹤詞、但同產業同類型高風險報導 ≥ 3 則，自動建立「新興風險」議題，提示評估是否納入追蹤。
- **十大重要緊急情資**：近 48 小時內，依風險等級、來源可信度、官方公告、時效、報導家數與議題影響綜合評分（總覽頁與左側「十大要聞」，研析簡報第一節亦同）。同一事件只列一則、同一主題最多兩則（其餘列為相關報導），僅有轉載來源的事件不列入，且**每則必附摘要**。
- **各產業重點新聞**：每個產業取近 24 小時內重要性評分達 50 分的新聞，最多 5 則，**未達門檻不補足**（當天無重要新聞的產業不列出）；須與追蹤議題相關，或屬官方公告／A 級來源之高風險報導，每則皆附摘要。門檻與數量可在 `config/sources.json` 的 `sectorTop` 調整（perSector、windowHours、minScore）。產業歸屬：詞典證據薄弱時改依相關追蹤議題的產業。
- **摘要**：不再為每則新聞補抓摘要，只針對重要性排名前 40 個事件及各產業當日重點新聞補齊（Google News 連結解碼後讀取原文描述或導言），確保十大要聞皆有摘要；其餘新聞維持來源原有摘要。摘要一律完整呈現、不以「…」截斷，不完整者以完整子句結尾並附原文連結。
- **來源判讀**：依來源登錄表區分台灣／陸港／國際／社群自媒體，並分 A（官方、通訊社、權威財經與產業專業媒體）、B（主流媒體）、C（聚合轉載、投資部落格、新聞稿、自動生成內容）三級。熱度與立場依可信度加權（A 1.0／B 0.8／C 0.35）。
- **交叉佐證**：議題可信度依近 3 日 A/B 級來源家數判定（高：≥3 家且含 A 級；中：≥2 家或含 A 級；低：其餘）。高風險／警戒議題若僅有低可信來源，自動降一級並標示「待查證」。新興議題須至少 2 家 A/B 級來源。
- **兩岸敘事**：內外對照並列國際外媒、台灣媒體、陸港媒體（含官媒）與社群自媒體；另計「兩岸敘事落差」指數。
- **同一事件歸併**：多家媒體轉載或報導同一事件時合併顯示，並列出其他報導來源；代表報導優先取 A 級。
- **時間基準**：熱度以滾動 24 小時計算（非日曆日），避免清晨資料尚少時預警全面消失；每則情資顯示發布時刻。
- **標題清理**：自動移除網站名稱與欄目尾綴（如「- 日報」「| 國際焦點 | 國際」「| 民視新聞網」），依來源名稱、常見欄目詞與語料中重複出現的尾綴判定。
- **分段載入**：頁面先載入近 48 小時的核心資料（約 2 MB，壓縮後約 1 MB），完整 7 日情資於背景補齊，手機也能快速開啟。
- **新進榜**：十大要聞與各產業要聞中，相較上次離開頁面時新進入榜單者標示「新進榜」。
- **部署**：失敗時自動等待重試；資料存於 `intel-data` 分支，避免多次上傳時互相衝突。

## 六、已知限制與資安

- 立場、風險、議題類型為**規則式初判**，適合排序與示警，不取代人工研判；畫面與簡報均有標示。
- PTT、Dcard、Nikkei 等網站的 robots.txt 禁止爬蟲，未納入。
- GitHub Pages 網站**對外公開**。內部研判請寫在網頁「內部研判備註」（只存本機），勿寫入 `config/analysis.json`。

## 七、本機測試

```bash
pip install -r requirements.txt
python scripts/fetch_intel.py --all-queries
python -m http.server 8000      # 瀏覽 http://localhost:8000
```
