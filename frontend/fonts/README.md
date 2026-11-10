# 字型檔

一般頁面走系統字體堆疊，`brand.css` 不載入字型檔。

只有工地看板（報紙版，`site-board-news.css`）用到這裡的 `NotoSerifTC-board.woff2`：
Windows 11 內建 Noto Serif TC 的子集（Big5 常用＋次常用字，粗細 200～900），
由 `backend/tools/build_board_font.py` 產生，授權見 `OFL-NotoSerifTC.txt`（SIL OFL 1.1）。
放進專案是為了內網連不到 Google Fonts 時看板字型與版面不變。雲端建置（`build_frontend.py`）不帶這個資料夾。
