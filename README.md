# sub-translator

輕量級日文硬字幕（Hardsub）AI 全自動辨識、翻譯與外掛字幕製作工具，內建深色系 Web UI、批量排隊與影片同步預覽字幕編輯器。適合部署於 HomeLab / NAS / Dockge。

## 功能特色

- **全自動管線**：抽幀去重 → 15 張預檢快篩 → Vision LLM OCR →（選用）本機離線語音辨識交叉校對 → 上下文翻譯＋潤飾 → 匯出 `.ass` / `.srt`
- **上下分層排版（`.ass`）**：有配音角色自動置頂（`Top`）、無配音角色置底（`Bottom`），同畫面兩人對話互不遮擋
- **輕量 Web UI（零外部 CDN）**：
  - 瀏覽媒體庫、釘選常用資料夾、批量勾選加入佇列
  - 手動／自動標記「無字幕」影片，全選排隊自動略過
  - API 設定檔切換（可自訂多組 OpenAI 相容供應商，金鑰存於 `work/profiles.json`）
  - 一鍵拉取 `/models` 下拉選單、一鍵測試 API 可用性
  - 遇到 API 免費額度耗盡（`429` / `402`）自動暫停，支援倒數等待重置後續跑與 Telegram 通知
- **內建字幕編輯器（`/editor`）**：
  - HTML5 `<video>` HTTP 206 Range 串流，點任一句自動跳轉畫面並即時預覽
  - 一鍵切換 `Top` / `Bottom`、新增／刪除／拆分／合併、整批平移時間軸
  - `Ctrl+Z` 復原、`Ctrl+S` 存檔（自動建立 `.bak` 備份）、日文原文對照

## 快速開始（Docker Compose）

```bash
git clone https://github.com/marker1111014/sub-translator.git
cd sub-translator

cp .env.example .env
cp config.example.yaml config.yaml
# 編輯 compose.yaml 將 ./media:/media 改成你的影片資料夾路徑

docker compose up -d --build
```

啟動後開啟瀏覽器前往 `http://<主機IP>:8890`。

> 可直接在 Web UI 的「模型與翻譯設定」填入任何 **OpenAI 相容 API**（Base URL、模型名稱、API Key）並儲存成設定檔，不必手動重啟容器。

## （選用）本機離線語音交叉校對

若想在無 GPU 環境（CPU）下啟用零費用、零限流的日文語音輔助（用於修正 OCR 漏字與判斷有配音角色），可自行下載 **ReazonSpeech ja-en Zipformer INT8**（`sherpa-onnx` 格式）並放到 `./models/reazonspeech-ja-en-int8/`，再於 `config.yaml` 將 `audio.enabled` 改為 `true`。

## 資安說明

- API Key 與設定檔僅儲存於本機掛載的 `work/keys.json` 與 `work/profiles.json`（權限 `600`），前端介面只顯示遮罩後 4 碼。
- 本專案僅建議於**內網／VPN（如 Tailscale）**使用，請勿直接將未加驗證的埠口暴露至公網。

## License

MIT
