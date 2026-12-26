# NatureStone

天然石材审图、效果排板与受控 AI 协作系统。新项目独立维护，架构来源和固定参考版本见 [UPSTREAM.md](UPSTREAM.md)。

当前仓库是一套可运行的本地 Web 与 Python 核心：DXF/PDF 接收、人工确认、独立大板建档、限制区避让、简单异形排板、效果与出材分开评分、受控模型观察和对话、版本定稿及 PDF/DXF/CSV 交付。加工几何、碰撞、锯缝和回读由确定性代码处理；未配置模型时这些功能照常工作。

## 启动

当前工作区已经建立 `.venv`。安装来自本机已有的 Python 3.10 依赖副本，没有访问包索引，也没有改动参考项目。正常联网环境可用 `python -m pip install -e ".[dev]"` 重建。

```powershell
.\.\scripts\run.ps1
```

打开 <http://127.0.0.1:8000>。接口文档在 `/docs`，健康检查在 `/api/health`。

可向运行中的服务写入一组可浏览的演示数据，包含六个规格件、两张独立大板、一个已确认裂纹、三个策略和一个定稿方案：

```powershell
$env:PYTHONPATH = "src"
$env:NATURESTONE_URL = "http://127.0.0.1:8000"
.\.venv\Scripts\python.exe examples\seed_demo.py
```

演示脚本可重复执行；同一演示项目已有图纸时会直接退出。

## 配置多模态模型

服务遵循 OpenAI 兼容的 `chat/completions` 约定，模型需同时支持图片 URL、JSON Object 输出；视觉调用请求也会记录用量。密钥只从服务端环境读取：

```powershell
$env:NATURESTONE_AI_BASE_URL = "https://your-provider.example/v1"
$env:NATURESTONE_AI_API_KEY = "..."
$env:NATURESTONE_AI_MODEL = "your-multimodal-model"
.\.\scripts\run.ps1
```

适配器位于 `infrastructure/ai_gateway.py`，它只返回解析后的 JSON。图片会发送到所配置的云服务，按部署的数据要求选择供应商。

- 对话根据当前项目快照回答，可以提出修改权重、统一纹理方向、增加配套关系或生成方案四类有类型草案。草案保存在 `ActionProposal`，确认前不改变效果要求和方案。
- 视觉观察可读取 PDF 页或 PNG/JPEG。结果只能是 `candidate`，保留区域、模型、输入摘要和置信度；它不能确认尺寸、修改轮廓或定稿。
- 图纸中的文字作为数据送入模型；业务工具只有固定白名单，模型没有文件、数据库、Shell 或任意代码工具。
- 模型未配置、超时或返回不符合契约时，运行记录失败，核心接口不依赖它。

## 关键规则

- 所有加工长度保存为整数微米，图像像素不直接成为加工坐标。
- DXF 的闭合直边多段线形成候选零件；圆弧、圆、样条、含 bulge 的弧段与未闭合轮廓进入审图问题，不自动近似。首版加工几何没有内孔。
- 新读取的零件为候选；存在未解决错误时不能确认。PDF 文字和有标模型的观察也始终先是候选。
- 大板必须有可用标定才能确认。未确认的限制区不约束排板，确认后的裂纹等限制区参与缓冲和独立复核。
- **强制切割边距规则 `cut.contour-inset-5mm`**：大板实际轮廓内缩 5 mm 后的区域才可用于摆放和切割。内缩量以毫米计算，不从边距或效果权重中扣减；扫描测量与排板引擎共用同一数值。
- 排板使用边部余量、锯缝、允许旋转和真实大板轮廓；硬性对纹要求同板且旋转相差 180°。算法放入后仍由校验器重新检查件数、越界、限制区、重叠、方向及色差。
- 出材率同时显示成品面积除以耗用大板总面积的综合值，以及扣除限制区后的可用区利用率。锯缝面积按轮廓周长估算，尾料单列。
- 移动已锁定零件前必须先解除锁定。定稿方案不接受位置修改；新定稿会将旧定稿标为被替代。
- PDF、DXF 与清单引用同一方案版本。DXF 按毫米写出，交付前重新解析并核对零件数和面积。

## 排板前的扫描资料清理分项

工作台把「大板扫描资料清理」作为独立分项（步骤 02），排在效果排板之前。清理档案保存在 `data/scan_cleanups/<清理编号>/`，同时由 SQLite 保存可查询状态；每张扫描一个独立目录，不覆盖原始文件。`PlanningService` 只接受由已确认清理档案生成的大板，旧版手工录入大板仅保留作历史演示。

清理顺序和留档内容：

1. **保留原图**：原 JPEG/PNG 按上传字节写入 `original/`，校验 SHA-256，不重编码、不更改宽高。原始扫描、轮廓线图、掩膜和清洗底图都保持原始像素尺寸。
2. **尺寸与真实轮廓**：复用 189 号扫描标定与轮廓提取，记录实际外接尺寸、净面积、真实轮廓顶点（原始像素及毫米）和内退 5 mm 可用区。189 号实物标尺参数已经预填；其他扫描须提供自己的标尺每格像素与零点，或通过识别接口的 `mm_per_px_x/y` 提供每像素毫米数。
3. **人工彩色瑕疵标记笔**：裂纹红色、孔洞黄绿色、色斑/污染橙色、崩边/边损紫色。笔画保存为原始像素坐标和笔宽，生成独立透明复核层、并集掩膜和按类型掩膜；不写入原图或取纹底图。确认整板后，笔画缓冲区换算为毫米多边形，写入 `avoidance_mm.json` 并成为排板大板的已确认限制区，后续排板必须避让。
4. **Lab 底色候选**：把原始 RGB 转为 CIE L*a*b*（D65），平滑后对 L*、a*、b* 分别计算稳健中位数和 MAD，识别底色偏亮、偏暗、偏暖、偏冷区域，在独立的 RGBA 图层用半透明颜色显示。算法版本、灵敏度、阈值、像素数和面积写入 `lab/lab_analysis.json`；结果只是候选，仍需人工判断。
5. **人工确认并隐藏**：人确认底色判断正确后，清理记录保存确认人与时间，`overlay_visible=false`，最终显示切到 `final_effect_base.png`，只显示原始扫描像素与透明轮廓，无 Lab 或瑕疵叠色。半透明图层和复核快照仍保存在 `lab/` 供追溯，但默认不显示；调整灵敏度重新分析会重新进入待确认状态。

主要接口（`/docs` 可查看完整契约）：

- `POST /api/projects/{project_id}/scan-cleanups?filename=...&label=...`：上传扫描原件并生成轮廓、尺寸和 Lab 候选。
- `POST /api/scan-cleanups/{id}/recognize`：用另一组标定/阈值重新识别，不改变原始图。
- `POST /api/scan-cleanups/{id}/lab/analyze`、`POST .../lab/confirm`：按灵敏度生成候选，或记录人工判断并隐藏半透明层。
- `PUT /api/scan-cleanups/{id}/defects`：整体保存当前人工笔画；传空列表表示人工确认没有瑕疵。
- `POST /api/scan-cleanups/{id}/confirm`：在 Lab 经人工确认后锁定整板清理资料，生成排板大板、已确认避让区和 `cleanup_manifest.json`。
- `GET /api/scan-cleanups/{id}/layers/{layer}`：读取原图、无叠色底图、轮廓、Lab 或瑕疵复核图层；工作台画布在浏览器内只为显示而适配宽度，图层文件本身保持原生像素。

通用 `PlanningService` 只把清理状态为 `confirmed`、且 `slab_revision_id` 指向本档案生成的已确认大板作为排板输入。桥切交付脚本同样改为强制传入 `--cleanup-manifest data/scan_cleanups/<编号>/cleanup_manifest.json`：校验原件 SHA-256、整板与 Lab 的人工确认状态，只从 `final_effect_base.png` 取最终底图，并逐件检查成品与 5 mm 刀缝是否碰到已确认人工瑕疵的避让缓冲区（保持 5 mm 间距）。未确认、Lab 仍可见、原图不匹配或碰到瑕疵时，排板在写出取纹和交付前终止。工作日志中 12 月 25 日的旧桥切命令是制度变更前的历史记录；新执行需要先由人在工作台确认清洁档案，再传 `--cleanup-manifest`。

每个档案的典型持久化布局：

```text
data/scan_cleanups/<清理编号>/
  original/                  与上传完全相同的原件字节
  layers/                    轮廓线图、掩膜、RGBA 最终底图（原始宽高）
  lab/                       Lab 半透明层、标签掩膜、统计 JSON、复核快照
  annotations/               人工色笔透明层、总掩膜、分色掩膜、笔画 JSON
  measurement/               标尺标定、顶点 CSV、测量 JSON 与中间产物
  avoidance_mm.json          已确认瑕疵换算后的毫米避让多边形
  cleanup_manifest.json      确认后的完整清单与文件记录
```

## 大板扫描测量

`scan_measure` 根据扫描图底部水平厘米标尺与左侧竖向厘米标尺拟合像素—毫米映射，不读取刻度数字猜测长度。它从黑色背景中分离最大连通板面、填平内部纹理暗孔、保留真实凹边，再将边界简化为可回读的毫米多边形。

```powershell
$env:PYTHONPATH = "src"
.\.venv\Scripts\python.exe scripts\measure_scan.py "C:\path\to\scan.jpg" --output-dir output\scan
```

输出包括绿线轮廓原尺寸标注图、移除标尺与黑底的透明 RGBA 板面、轮廓掩膜、逐顶点像素/毫米 CSV 和完整测量 JSON。绿线在 4 倍画布上抗锯齿后缩回，中心沿亚像素轮廓；清洗图保留原始纹理像素。尺寸取轮廓外接范围，面积取实际凹多边形净面积，并同时报告外接矩形面积及阈值敏感性。当前标尺适配器针对每 20 mm 一刻度的 `1919×1280` L 形实物标尺扫描，其他扫描格式需要先增加标尺布局适配。

命令行默认使用经确认的固定换算 `10.5144 px = 20 mm`，水平和竖向采用同一比例，零点采用实物刻度线拟合原点。报告仍附带自动拟合结果用于审计。也可审计性地改用其他人工标定，例如每个刻度间隔按 10 个源图像像素计算：

```powershell
.\.venv\Scripts\python.exe scripts\measure_scan.py scan.jpg --output-dir output\manual --pixels-per-tick 10 --origin-x-px 36.5 --origin-y-px 1241.5
```

人工模式在报告的 `calibration.mode` 中标为 `fixed_user_scale`，并保留拟合结果用于对照。JPEG 若只有默认 72 dpi 显示值而没有物理密度元数据，72 dpi 不能替代图中的实物标尺。

## 代码边界

```text
src/naturestone/
  domain/          版本、审批、微米几何与错误契约
  application/     审图、大板、排板、交付、受控助手
  infrastructure/  SQLite、内容寻址文件、多模态网关
  api.py           HTTP 接口与静态工作台挂载
web/               无外部构建依赖的中文工作台
tests/             领域、排板回读、AI 权限和 API 回归
examples/          演示数据生成器
```

领域层不引用 FastAPI、模型或文件系统。产物使用 SHA-256 内容寻址；任务输入包含版本、策略和参数摘要，相同输入与策略会复用候选方案。SQLite 存储与本地文件使单机运行和测试自包含。

## 当前边界

这是计划中的首个纵向版本，已经验证核心闭环、网页交互和本地单机运行。以下生产能力尚未接入，不应把本地演示接口直接暴露到公网：

- PostgreSQL、Redis 队列和 S3 适配器接口已在设计上预留，当前运行实现为 SQLite、进程内算法和内容寻址本地文件。
- 身份依赖反向代理提供的 `X-User-Id`、`X-User-Role`；本地默认是管理员。生产环境需要可信单点登录或令牌校验，并清除外部传入的同名请求头。
- 扫描图可由模型提出文字、裂纹、孔洞和色斑候选，但没有把像素多边形自动转成确认加工轮廓的完整交互编辑器；当前可通过建档和限制区 API 录入经确认的几何。
- 排板是确定性的多轮最左最低可行位置启发式，可处理多个策略并保证合法，不承诺全局最优。效果分数依据已确认大板表面参数和配套关系，是方案比较依据，仍需排板人员结合目标图判断。
- 外部 MCP 平台适配和 Redis 长任务进度流尚未实现；网页与 HTTP API 已共用同一应用服务。

验证命令：

```powershell
.\.\scripts\test.ps1
node --check web\app.js
```

