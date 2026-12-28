# 图搜同款与 HTML 商品页

上传一张商品图，分别搜索 Lazada 菲律宾、TikTok Shop、Amazon 美国和 Shopee 菲律宾。四站合计最多保留 50 个同款候选。根据入选商品的公开标题和摘要，重新撰写中文标题、详情、亮点及规格，保存为独立 HTML 文件。页面附有来源链接和待核实事项，便于发布前检查。

## 启动

使用 Python 3.10 或更高版本。首次安装时在项目根目录执行以下命令，已有虚拟环境可跳过第一行。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

在项目根目录的 `.env` 中设置密钥。已有有效配置时保留原值。所选模型需支持图片输入和所选接口的 JSON 输出。

```dotenv
OPENAI_API_KEY=填写自己的密钥
TAVILY_API_KEY=填写自己的密钥
OPENAI_MODEL=gpt-4.1-mini
OPENAI_BASE_URL=
OPENAI_API_MODE=responses
TAVILY_SEARCH_DEPTH=advanced
MAX_UPLOAD_MB=10
```

```bash
.venv/bin/python -m uvicorn main:app --reload
```

打开 <http://127.0.0.1:8000>，上传 JPEG、PNG、WebP 或非动画 GIF，点击「寻找同款并生成商品页」。完成后可打开新页面或下载 HTML。按 Ctrl+C 停止服务。

网页会显示当前搜索轮次、新增候选、累计通过数量和商品页生成状态。结束后会显示耗时、搜索返回条数、去重后商品数及入选数量。若没有生成 HTML，结果区会说明原因。终端也会逐步记录这些计数，无需打开浏览器开发者工具。

## 使用自有 OpenAI 兼容网关

将 `OPENAI_BASE_URL` 设为受信任的 API 根地址，例如 `https://gateway.example.com/v1`。填写网关实际使用的路径前缀，省略末尾的 `/responses` 或 `/chat/completions`。留空时使用 OpenAI 官方地址。请求会将密钥、图片和商品数据发往所选服务，请核对地址，并使用网关对应的 `OPENAI_API_KEY` 和 `OPENAI_MODEL`。

| 网关提供的接口 | OPENAI_API_MODE | 输出要求 |
| --- | --- | --- |
| `/v1/responses` | `responses` | 支持 JSON Schema 结构化输出 |
| `/v1/chat/completions` | `chat` | 支持 JSON 对象模式 |

修改 `.env` 后，按 Ctrl+C 停止原进程并重新启动。已导出的同名环境变量优先于 `.env`。如果需要使用 HTTP 代理，可以另外设置 `OPENAI_PROXY`，格式为 `http://主机:端口`，只影响模型请求。网关地址填在 `OPENAI_BASE_URL`。

遇到 502 时查看网页中的具体提示。`/health` 只表示本地服务已启动。

- 连接被拒绝或网络不可达时，检查 API 地址和网络。
- 上游返回 401 或 403 并提示密钥无效时，请确认密钥属于该网关及对应的服务路径。应用通过 `Authorization: Bearer …` 发送密钥，`OPENAI_API_KEY` 只填写密钥本身。能读取 `/v1/models` 不代表能调用推理接口。
- 如果网关返回模型不可用或 404，请核对 API 根路径、接口模式和模型名。请使用网关授权的视觉模型。

## 文件和链接

- 文件自动保存在项目的 `products/<随机编号>.html`，可双击离线查看。参考商品链接需要联网访问。
- 服务运行时可通过 `http://127.0.0.1:8000/products/<随机编号>.html` 访问。该链接仅在本机可用。生成文件不会自动发布到电商平台。
- 默认不将上传的图片写入商品页。勾选「将上传的原图嵌入 HTML 一起保存」会将原始文件及其可能包含的元数据一并嵌入。图片会发给配置的模型服务做识别，英文搜索词会发给 Tavily。
- 页面没有登录鉴权，能访问服务并持有链接的人都能打开。文件持续保留，删除对应 HTML 文件后该链接失效。部署在公网前请配置访问控制。

## 筛选规则与费用

每张图最多使用 4 组搜索词，每轮分别请求 4 个站点，每站最多取 20 条。按平台和商品编号去重，过滤搜索页、视频页等非商品链接。模型根据图片提取的外观特征、品牌型号和公开网页摘要判断同款，未逐张比对商家原图。仅保留判为同款且匹配分达到 85 的商品，先按匹配分、再按描述完整度降序排列。

满 50 条后停止下一轮搜索。公开收录、页面格式和可用摘要会影响数量及准确度。少于 50 条时按实际数量返回，没有符合条件的商品时不生成文件。文案生成或保存失败时仍可查看入选链接。

一次上传最多触发 16 次 Tavily 搜索，以及 OpenAI 图片识别、分批评分和文案生成调用，均可能计费。耗时取决于外部服务，可能需要几分钟。

## 接口与测试

```bash
curl -F 'file=@item.jpg' -F 'include_image=true' http://127.0.0.1:8000/api/search
```

`include_image` 可省略，默认值为 `false`。响应中的 `results` 是入选商品列表。生成成功时 `page.url` 和 `page.download_url` 分别为预览和下载的相对路径，`page.title` 为新标题。未生成时 `page` 为 `null`，原因见 `notice`。

默认请求一次性返回 JSON。`stats.raw` 是搜索返回的总条数，`stats.candidates` 是筛选详情链接并去重后的商品数，`stats.elapsed_seconds` 是服务端处理耗时。网页通过 `Accept: application/x-ndjson` 请求逐行 JSON。每个 `progress` 事件带有 `message`，最后一行是携带完整 `data` 的 `result` 或携带 `status`、`detail` 的 `error`。流式请求开始后，HTTP 200 只表示已建立响应，最终状态以最后一个事件为准。

以下命令运行使用模拟外部接口的本地测试，不消耗 API 额度。

```bash
.venv/bin/python -m pytest -q
```
