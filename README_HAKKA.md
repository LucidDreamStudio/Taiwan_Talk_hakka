# 客語題庫建置／上傳腳本

這一包是依既有正式題庫 pipeline 改成的客語版本。既有題型結構、lesson/question ID 形式、音檔 manifest 與 Firebase URL 使用方式都保留；客語資料使用 `hakka` 欄位，不使用 `tailo`。

## 1. 固定資料夾

專案根目錄預計放在：

```text
/Users/yuxuanwen/development/Taiwan_talk/taiwantalk_hakka_script/
```

海陸腔基礎級目前請這樣放：

```text
taiwantalk_hakka_script/
├── excel/
│   └── hailu/
│       └── basic/
│           └── *.xlsx                 # 這一層只能放 1 份題庫 xlsx
│
├── audio/
│   └── hailu/
│       └── basic/
│           ├── words/                 # 詞彙 MP3
│           └── sentences/             # 例句 MP3
│
└── generated/
    └── hailu/
        └── basic/                      # 腳本自動產生，不必手動整理
```

詞彙音檔範例：

```text
audio/hailu/basic/words/海陸-基礎級-詞彙-18-052.mp3
```

例句音檔範例：

```text
audio/hailu/basic/sentences/海陸-基礎級-例句-18-052.mp3
```

有多條例句時會保留獨立例句編號，例如來源 `1-4-1`、`1-4-2`：

```text
海陸-基礎級-例句-1-004-1.mp3
海陸-基礎級-例句-1-004-2.mp3
```

兩句仍共用同一個詞目 `1-4`，所以詞彙音檔只有：

```text
海陸-基礎級-詞彙-1-004.mp3
```

MP3 **不用轉 M4A**。上傳時 MIME type 會使用 `audio/mpeg`。

## 2. dialect / level 固定名稱

```text
hailu               海陸腔
sixian              四縣腔

basic               基礎級
elementary          初級
intermediate        中級
upper_intermediate  中高級
advanced            高級
```

後續例如海陸初級就放：

```text
excel/hailu/elementary/
audio/hailu/elementary/words/
audio/hailu/elementary/sentences/
```

四縣基礎級則是：

```text
excel/sixian/basic/
audio/sixian/basic/words/
audio/sixian/basic/sentences/
```

## 3. 安裝套件

```bash
cd /Users/yuxuanwen/development/Taiwan_talk/taiwantalk_hakka_script
python3 -m pip install -r requirements.txt
```

需要的套件包含 `pandas`、`openpyxl`、`odfpy`、`tqdm`、`jieba`、`firebase-admin`。

## 4. 建題庫 CSV

海陸基礎級：

```bash
python3 run_build_all.py --dialect hailu --level basic
```

這一步會：

1. 讀 `excel/hailu/basic/` 唯一一份 xlsx。
2. 轉成 `generated/hailu/basic/hakka_normalized.ods`。
3. 產生 `profile.json` 與 `lesson_map.json`。
4. 建立各題型 CSV 到 `generated/hailu/basic/csv/`。

目前這份海陸基礎級資料正規化結果為：

```text
483 個有效詞目
483 個義項
554 條獨立例句
```

來源編號不會用 Excel row number 重編。像 `1-4-1` / `1-4-2` 會保留為兩條獨立例句。

## 5. 上傳音檔前先驗證檔名

音檔全部放好後先跑：

```bash
python3 validate_hakka_audio.py --dialect hailu --level basic
```

現在這份基礎級應預期：

```text
詞彙 MP3：483
例句 MP3：554
```

只要有缺檔或命名不符，程式會停止並寫：

```text
generated/hailu/basic/audio_validation.json
```

若資料夾中刻意多放了其他 MP3，可使用：

```bash
python3 validate_hakka_audio.py --dialect hailu --level basic --allow-extra
```

## 6. Firebase Service Account

**本壓縮檔沒有附 service account JSON。**

可把原本題庫上傳使用的：

```text
taiwan-talk-firebase-adminsdk-fbsvc-d98423a0c5.json
```

複製到 `taiwantalk_hakka_script/` 根目錄；或設定：

```bash
export GOOGLE_APPLICATION_CREDENTIALS="/你的實際路徑/service-account.json"
```

## 7. 上傳客語音檔並建立 URL manifest

先 dry-run（不碰 Firebase）：

```bash
python3 upload_hakka_audio.py --dialect hailu --level basic --dry-run
```

確認後正式上傳：

```bash
python3 upload_hakka_audio.py --dialect hailu --level basic
```

Storage 位置固定為：

```text
audio/hakka/hailu/basic/words/
audio/hakka/hailu/basic/sentences/
```

上傳完成後會自動產生：

```text
generated/hailu/basic/words_audio_manifest.json
generated/hailu/basic/sentence_audio_manifest.json
```

manifest 內保留 `filename`、`gs`、`url`；題目資料仍只引用 Storage URL/GS，不會把 MP3 塞入 Firestore。

## 8. Firestore 題庫 dry-run

音檔 manifest 產生後，先執行：

```bash
python3 run_upload_all.py --dialect hailu --level basic
```

**不加 `--write` 永遠是 dry-run，不會寫 Firestore。**

確認輸出路徑正確後，正式寫入：

```bash
python3 run_upload_all.py --dialect hailu --level basic --write
```

客語 Firestore 固定為：

```text
/hakka_lesson/{dialect}/lessons/{lesson_id}/{question_type}/{question_id}
```

例如海陸腔：

```text
/hakka_lesson/hailu/lessons/lesson1/audio_fill_choice/lesson1-1
```

四縣腔則自然會寫到：

```text
/hakka_lesson/sixian/lessons/lesson1/audio_fill_choice/lesson1-1
```

## 9. 五個級別的 lesson 範圍

Firestore 路徑目前沒有額外的 level 層，所以不同級別不能都從 `lesson1` 開始，否則會覆蓋前一級資料。腳本已固定區段：

```text
基礎級 basic               lesson1  ~ lesson18
初級 elementary           lesson19 ~ lesson36
中級 intermediate         lesson37 ~ lesson54
中高級 upper_intermediate lesson55 ~ lesson72
高級 advanced             lesson73 ~ lesson90
```

分類編號是該級別的 offset。例如：

```text
基礎級 1人體與醫療  -> lesson1
基礎級 18時空...    -> lesson18
初級   分類1         -> lesson19
初級   分類18        -> lesson36
```

若某一級官方資料沒有某個分類（例如目前基礎級沒有分類 10），該 lesson 自然不產生資料，不會把後面的分類往前擠。

## 10. 客語欄位命名

客語題目不使用 `tailo` 欄位。對應欄位已改成 `hakka`，例如：

```text
answer_hakka
cloze_hakka
options_hakka
sentence_text_hakka
lex.hakka
example.hakka
token.hakka
```

原本與語言無關的欄位維持不變，例如：

```text
hanji
mandarin
lex_audio
ex_audio
token_audio
audio_url
question_id
question_type
lesson_id
```

## 11. 目前資料的特殊保護

客語的 `nan` 可以是真正的合法標音，不是 pandas 的 NaN。客語版已改成不會把字串 `nan` 當成空值。

目前來源中有一筆詞彙「難」的詞彙標音為空，但例句能在一對一字／音節對齊下保守推出 `nan`；prepare 時會顯示 WARN，而不是靜默亂填。若未來遇到不能安全推導的缺值，腳本會停止，不會猜答案。

## 建議實際執行順序

```bash
# 1. 安裝依賴
python3 -m pip install -r requirements.txt

# 2. 題庫正規化 + 建所有 CSV
python3 run_build_all.py --dialect hailu --level basic

# 3. 檢查 483 個詞彙 + 554 個例句 MP3 是否全部對上
python3 validate_hakka_audio.py --dialect hailu --level basic

# 4. 音檔 dry-run
python3 upload_hakka_audio.py --dialect hailu --level basic --dry-run

# 5. 正式上傳音檔並產生 manifest
python3 upload_hakka_audio.py --dialect hailu --level basic

# 6. Firestore dry-run
python3 run_upload_all.py --dialect hailu --level basic

# 7. 確認後正式上傳題庫
python3 run_upload_all.py --dialect hailu --level basic --write
```

