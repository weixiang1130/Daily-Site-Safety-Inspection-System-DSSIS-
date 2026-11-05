# 監視器截圖危害辨識——判讀步驟（規則 v1）

給 Claude 桌面版排程任務照做。每次從頭開始、不記得上一次，所以這份要完整。
判讀標準有實質修改時，`cctv_review.py` 的 `PROMPT_VERSION` 要加一號。

## 步驟

工作目錄：專案根目錄下的 `backend/onprem`。

1. 取清單：`python ../tools/cctv_review.py pending --date <今天 YYYY-MM-DD>`
   （設 `PYTHONIOENCODING=utf-8`）。輸出 JSON 含：
   - `pending`：待判讀截圖（`snapshot_id`、`camera`、`taken_at`、`image_path`）
   - `work_context`：當天 LINE 出工回報（棟別｜廠商｜人數｜工種｜施作）
   - `categories`／`category_guide`：可用的危害類別與各類別的法定應辦事項
   清單是空的就跳到第 5 步。
2. 逐張用 Read 看 `image_path` 的圖。可疑但太小的地方，用 Python（PIL）
   裁切放大到暫存資料夾再看——**看不清楚的不要猜**。
3. 每張判讀一筆，全部寫成一個 JSON 檔（放暫存資料夾，不要放進專案）：

   ```json
   {"reviewer": "<你的模型名稱>",
    "results": [
      {"snapshot_id": 12, "usable": true,
       "scene": "畫面描述：位置特徵、有哪些機具、人員在做什麼",
       "work_items": "推定工項（對照出工回報，寫出對應的廠商工項；對不到就寫看到的作業）",
       "people_count": 3, "risk_level": 2,
       "hazards": [
         {"category": "車輛機械", "severity": 3,
          "description": "具體看到的狀況（誰、在哪、做什麼、缺什麼）",
          "location": "畫面右側貨車斗",
          "suggestion": "具體可執行的改善作為"}
       ]}
    ]}
   ```

4. 寫入：`python ../tools/cctv_review.py record <JSON 路徑>`。驗證失敗會整批
   不寫入並說明原因，修正 JSON 後重跑即可（同版本重判會覆蓋舊結果）。
5. 產報告：`python ../tools/cctv_review.py report --date <日期>`（輸出 HTML 路徑），
   再跑 `summary --date <日期>`，把摘要（含所有「高」）回報出來。

## 判讀標準

- **只寫畫面上看得到的。** 不能因為出工回報有「吊料」就寫吊掛危害；
  出工回報只用來推定工項、幫助理解畫面。出工≠當下在場。
- **類別只能用清單裡的**：高處墜落、物體飛落、起重吊掛、倒塌崩塌、穿刺、感電、
  火災爆炸、車輛機械、防護具、物料堆置、其他。
  - 防護具：未戴安全帽、高處作業未見安全帶、打赤膊作業等。
  - 物料堆置：堆放阻礙通道或出入口、雜亂廢料、有倒塌滑落之虞的堆疊。
  - 車輛機械：人員進入機械作業半徑、站在車斗或貨叉上、無人引導的倒車。
  - 其他：真的歸不進前十類才用，description 寫清楚。
- **嚴重度**：3 高＝可能立即造成重傷或死亡（吊物下有人、開口無護欄旁有人作業、
  人員在運轉中機械旁）；2 中＝有明確缺失、有人暴露；1 低＝環境缺失，暫時無人暴露。
- **risk_level**：該張最高嚴重度；沒有危害填 0。
- **法規依據不要自己寫**：`record` 會依類別自動帶出已核對過的條文。
- `usable: false`：畫面黑、糊、被遮、夜間無作業。scene 寫原因，hazards 留空。
- `people_count`：看得出來的人數，不確定就寫看得到的最少人數。
- 同一個攝影機每天會拍好幾次、固定物（同一堆廢料）會重複出現，照樣列，
  但 description 寫具體，方便日後比對有沒有改善。
- 不要寫人名、車牌、廠商名稱到 description（報告可能會被轉出去）；
  工項對應寫在 work_items 即可。
