# 图搜同款、HTML 商品页与 Shopee 菲律宾站上架

上传一张商品图，分别搜索 Lazada 菲律宾、TikTok Shop、Amazon 美国和 Shopee 菲律宾。四站合计最多保留 50 个同款候选。根据入选商品的公开标题和摘要，重新撰写中文标题、详情、亮点及规格，保存为独立 HTML 文件。页面附有来源链接和待核实事项，便于发布前检查。

## 启动

使用 Python 3.10 或更高版本。首次安装时在项目根目录执行以下命令，已有虚拟环境可跳过第一行。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

在项目根目录的 `.env` 中设置密钥。已有有效配置时保留原值。所选模型和网关需支持一次输入多张图片（每批最多 9 张）和所选接口的 JSON 输出。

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

网页会显示当前搜索轮次、新增候选、累计通过数量和商品页生成状态。结束后会显示耗时、搜索返回条数、去重后商品数及入选数量。若没有生成 HTML，结果区会说明原因。终端也会逐步记录这些计数，并在每轮评分前逐条打印去重后新增的候选商品，包括平台、标题和商品链接。

## Shopee 菲律宾站上架

搜索完成后展开「上架到 Shopee 菲律宾站」。点击「生成英文文案」可根据已生成的资料起草英文标题和描述，这一步会额外调用模型。未找到同款时，草稿只参考图片识别结果。填写 SKU、菲律宾比索售价、库存和包裹信息后即可本地预览。生成 HTML、编辑和预览均不会发布商品。草稿保留在当前页面，刷新或重新搜索会重置表单。

### 首次连接店铺

本项目用 [GabMalta/shopee-sdk](https://github.com/GabMalta/shopee-sdk/tree/bba3b5614a090ca53edee636bc05288846d6983f) 对接 Shopee Open Platform v2。支持单个菲律宾店铺、单 SKU、单张自有主图。先在 [Shopee Open Platform](https://open.shopee.com/) 创建或使用有店铺、商品、物流及媒体权限的应用，登记自己控制的 HTTPS 回调域名。使用同一环境下的应用和店铺 ID。

将以下配置追加到项目根目录的 `.env`。用 `.venv/bin/python -c "import secrets; print(secrets.token_urlsafe(32))"` 生成独立的上架口令。只有这个口令需要在网页输入，任何持有它的人都可以操作已授权店铺。不要用平台密钥、店铺密码或其他服务的密钥作为上架口令。

```dotenv
SHOPEE_ENV=sandbox
SHOPEE_PARTNER_ID=应用的数字ID
SHOPEE_PARTNER_KEY=应用密钥
SHOPEE_SHOP_ID=菲律宾店铺的数字ID
SHOPEE_REDIRECT_URI=https://your-domain.example/shopee/callback
SHOPEE_PUBLISH_KEY=在此填入生成的随机口令
```

授权时使用你控制的回调页面，地址不带查询参数。页面应保留回调参数并避免记录、转发或公开授权码。终端运行以下命令。

```bash
.venv/bin/python shopee_publish.py
```

1. 打开终端打印的授权链接，用对应店铺账号授权。当前流程需要返回 `shop_id` 的单店铺授权。
2. 复制跳转后的完整地址，在原终端的隐藏输入提示处粘贴并回车。程序校验回调、随机状态值和店铺 ID 后换取令牌。不要把回调链接或令牌发送给其他人。
3. 重启服务。SDK 自动刷新访问令牌，令牌和提交记录保存在 `.shopee/<环境>/<应用ID>-<店铺ID>/`，已加入 Git 忽略列表。请限制该目录的读取权限，保持持久化存储。

### 预览与提交

1. 核实英文草稿和待确认事项，填写真实售价、库存和包裹尺寸。输入上架口令，点击「读取店铺与类目」。英文标题会发给 Shopee 获取推荐类目，未获得推荐时可以手动选择。
2. 检查店铺、类目、必填属性和物流渠道。按需填写仓库 ID、品牌 ID 和品牌原名。仅在确实无品牌且平台允许时填写 `0` 和 `No Brand`。
3. 点击「预览上架商品」，核对资料并勾选确认。提交后程序将上传图转为 JPEG，上传到 Shopee 并调用 `product/add_item`。商品创建成功会显示商品编号，正式环境还会显示商品链接。平台审核和最终可售状态以卖家中心为准。

默认环境为 `sandbox`。切换到正式店铺需将 `SHOPEE_ENV` 改为 `production`，填入正式环境的凭据，重新授权并重启服务。确认发布后会以 `NORMAL` 状态请求创建真实商品。部分需要嵌套属性、额外资质、多规格或多渠道组合的类目需在卖家中心处理。

同一环境、应用和店铺下，本服务通过本地 SKU 记录防止重复提交。图片上传失败可以重试。若商品创建请求超时或结果不明，先在卖家中心按 SKU 查找。只有确认未创建商品且没有请求在途时，才移走对应的 `.txt` 记录并重试。每份记录首行为 SKU，成功时第二行为商品编号。此保护不覆盖其他设备、其他应用或卖家中心手动创建的商品。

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
- 默认不将上传的图片写入商品页。勾选「将上传的原图嵌入 HTML 一起保存」会将原始文件及其可能包含的元数据一并嵌入。上传图和候选主图会发给配置的模型服务进行视觉比对，英文搜索词会发给 Tavily。候选主图只在内存中处理。
- 页面没有登录鉴权，能访问服务并持有链接的人都能打开。文件持续保留，删除对应 HTML 文件后该链接失效。部署在公网前请配置访问控制。

## 筛选规则与费用

每张图最多使用 4 组搜索词，每轮分别请求 4 个站点，每站最多取 20 条。按平台和商品编号去重，过滤搜索页、视频页等非商品链接。

程序读取公开商品页的主图标签、结构化商品数据或页面分享图。遇到登录限制、需运行脚本才能加载的图片、下载失败或无有效主图时，会跳过该候选。分享图有时与页面实际展示的主图不同。

每批将上传图与最多 8 张商品主图交给视觉模型逐一比对。评分和排序只看图片，标题、摘要和搜索词均不参与。仅保留模型判为同款且主图相似度达到 85 分的商品，按分数降序排列，同分保留检索顺序。标题和摘要用于显示和生成入选商品文案。

满 50 条后停止下一轮搜索。公开收录、页面格式和主图可用性会影响数量及准确度。少于 50 条时按实际数量返回，没有符合条件的商品时不生成文件。文案生成或保存失败时仍可查看入选链接。

一次上传最多触发 16 次 Tavily 搜索，以及 OpenAI 图片识别、分批评分和文案生成调用，均可能计费。图片输入会增加模型费用，耗时取决于主图下载和模型响应，可能需要几分钟。

## 接口与测试

```bash
curl -F 'file=@item.jpg' -F 'include_image=true' http://127.0.0.1:8000/api/search
```

`include_image` 可省略，默认值为 `false`。响应中的 `results` 是入选商品列表。生成成功时 `page.url` 和 `page.download_url` 分别为预览和下载的相对路径，`page.title` 为新标题。未生成时 `page` 为 `null`，原因见 `notice`。

默认请求一次性返回 JSON。`stats.raw` 是搜索返回的总条数，`stats.candidates` 是筛选详情链接并去重后的商品数，`stats.missing_images` 是没有可用主图而跳过的数量，`stats.elapsed_seconds` 是服务端处理耗时。网页通过 `Accept: application/x-ndjson` 请求逐行 JSON。每个 `progress` 事件带有 `message`，最后一行是携带完整 `data` 的 `result` 或携带 `status`、`detail` 的 `error`。流式请求开始后，HTTP 200 只表示已建立响应，最终状态以最后一个事件为准。

以下命令运行使用模拟外部接口的本地测试，不消耗 API 额度。

```bash
.venv/bin/python -m pytest -q
```
