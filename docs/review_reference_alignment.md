# 参考审图能力对标记录

参考：`C:\Users\drago\stonebot_artificial_layout_architecture` 固定提交 `34a07a32ea5fa4942dca3e89748cf9ab3228de7a`。
参考仓库无明确开源许可证，本项目按行为规格独立实现，不复制其源码、画像或专用资源。

## 第一阶段：画像与报告底座（已实现）

- `application/drawing_review.py`：版本化 `DrawingAuditProfile`，内置画像与 `configs/review_profiles/naturestone_straight_outline_v1.json` 一致；JSON 未知字段和越界阈值直接拒绝。
- `DrawingAuditReport` 落 SQLite；上传响应和项目快照返回报告，前端显示画像版本、展开图元数、候选数、错误和警告摘要。
- 保留嵌套块展开、候选人工确认、Finding 回链实体句柄和版本化报告。
- 基础阻塞规则：不支持曲线/含 bulge 多段线、未闭合、无效几何；天然石首版仍不自动近似曲线。
- 新增画像规则：闭合容差（仅报告 info 并去近似重合尾点）、排除线型、小面积警告、重复轮廓、轮廓重叠警告、嵌套孔洞/内环阻塞、预期轮廓数量、不支持的图元类型、重复文字。

### 第六阶段已实现：曲线与孔洞几何契约 v1（建模层）

- 新增 LineSegment、ArcSegment、EllipseArcSegment、SplineSegment 判别联合，坐标整数微米，角度/旋转整数毫度。
- Arc 用显式 start_angle_mdeg + sweep_angle_mdeg；椭圆弧用参数扫掠；样条 v1 仅接受显式夹持 NURBS、节点和可选正权重。
- CurveLoop 校验分段端点连续和首尾闭合（2 µm 舍入容差）；CurvedPartGeometry 支持一个外环和多个 holes 内环，schema_version=curve-geometry-v1。
- PartRevision.curved_geometry 可持久化，但主流程仍只用直边 outline；曲线/孔洞契约零件 outline 为空时继续被人工确认门阻塞，尚未放开排板。
- 已实现 domain/curve_ops.py：直线直接求值，圆弧/椭圆/夹持NURBS用弦高容差递归采样，生成带孔 Shapely 多边形；支持面积、包围盒、孔洞越界/重叠校验及旋转平移。源参数曲线不被采样结果反写。
- 已接入原生 DXF 读入：闭合 CIRCLE、整椭圆和可被 v1 契约表示的夹持 SPLINE 写入 PartRevision.curved_geometry；未闭合 ARC/椭圆弧及不满足 v1 契约的样条仍保持原始阻塞。应用层 curved_dxf.py 支持 OUTER/HOLE_n 图层写出直线、圆/圆弧、椭圆和 NURBS，并回读校验段类型、端点/中心/半径/角度/节点；仍不解除加工确认门。
- 已实现 domain/curved_planning.py 排板适配基础：placed_curved_polygon 支持旋转平移后的带孔碰撞多边形；curved_net_area_mm2 扣孔净面积；curved_cut_length_mm 计入外轮廓与全部孔边；curved_kerf_area_mm2 沿用正式排板半锯缝口径；check_curved_placement 检查半锯缝外扩后的内缩边界和大板已确认限制区缓冲。
- 已实现 find_curved_placement：按允许旋转顺序和确定性网格搜索首个合法落位，避开已占用零件的半锯缝外扩多边形，并受大板边界和限制区约束；无合法位置时明确返回 None。
- 已将曲线带孔几何接入 PlanningService 核心：_local_shape/_placed_shape 统一直边与曲线；候选筛选接受已确认且有 curved_geometry 的零件；面积排序、贪心落位、占用/半锯缝外扩、独立 evaluate、净面积、孔边锯缝与出材指标均使用带孔多边形。天然石大板筛选、实测表面评分、旋转/配套、锁定与公式不变。digest engine 升为 greedy-v2-curved，曲线弦高容差固定 10 µm并纳入输入摘要。已用已确认的带圆孔曲线板验证生成与故意越界独立校验。
- DeliveryService 已切换曲线/孔洞方案：DXF 用原生 LINE/ARC/CIRCLE/ELLIPSE/SPLINE 写出外环到 PLACEMENTS、孔到 PLACEMENTS_HOLE_n 并回读数量；PDF 按带孔采样多边形绘制外轮廓和孔；CSV 宽高与净面积来自统一 placed shape。带圆孔曲线板已完成 generate→evaluate→finalize，确认产出原生 DXF、PDF、CSV 与 bundle。
- 原生 DXF 读入已完成外环/内环组装：闭合圆、整椭圆、契约内闭合夹持样条按几何包含关系组成 CurvedPartGeometry（直接内环为 holes，三层及以上岛中岛仍阻塞）；无错误的原生曲线零件现可人工确认，并贯通 PlanningService、独立校验、定稿与 DXF/PDF/CSV 原生交付。部分圆弧、非默认 OCS、非闭合/超契约曲线仍阻塞。
- 系统正式交付仍仅 DXF/PDF/CSV，不含机床 G 代码或桥切后处理；后续若接机床需另建刀路/后处理模块。

## 后续阶段：达到参考项目同等能力仍需完成

### 第五阶段已实现：材质提取、别名归并与冲突规则

- 画像 material_pattern 必须含命名分组 material，可从归属到零件的标签提取材质，并支持可选 number 命名分组。
- material_aliases 将别名归并到标准材质组；成功后写入 PartRevision.material_group。
- allowed_material_groups 非空时，白名单外材质形成 material.not-allowed 图纸级错误并阻塞确认；标签不符合材质规则形成 material.unparsed-label 警告。
- 同一编号对应多个归并后材质组时形成 material.conflicting-number 图纸级错误。未配置 material_pattern 时保持原板号归属且不猜测材质。

### 第四阶段已实现：旧式二维 POLYLINE 直边读取

- 旧式二维 POLYLINE 的直边闭合轮廓进入与 LWPOLYLINE 相同的候选、重复/重叠、嵌套、小面积、标签归属与人工确认流程。
- POLYLINE 含 bulge、未闭合或属于三维/网格多段线时分别产生 error Finding 并阻塞确认，不自动展平曲线。

### 第三阶段已实现：直边 LINE 线链恢复

- 允许图层上的 LINE 按画像 line_chain_tolerance_mm 做端点聚类并构建无向图；纯闭环且无分叉时按节点顺序恢复为直边候选零件，记录 geometry.line-chain-recovered info 和全部实体句柄。
- 开放线链记录 geometry.line-chain-open 错误，分叉/多闭环/度异常记录 geometry.line-chain-branch 错误并保留相关边证据，不能人工确认。
- 恢复的闭合线链与 LWPOLYLINE 一样参与重复、重叠、嵌套、小面积、标签归属和排板候选门禁。

### 第二阶段已实现：标注归属与图纸级问题处置

- TEXT/MTEXT 编号按所在轮廓做包含归属，支持可配置的标签图层、编号正则和最近轮廓回退半径；成功归属后零件编码采用真实板号。
- 重复编号不自动任选；一个轮廓命中多个不同编号时取消自动归属并形成 `numbering.conflict` 错误；轮廓无编号、编号落在轮廓外分别形成缺失/未归属警告。
- 图纸级问题具有 `proposed/confirmed/resolved/dismissed` 状态、处理人和时间，可通过 `POST /api/audit-reports/{id}/issues/{index}/decision` 人工处置；未处理或已确认的图纸级错误继续阻塞零件确认，已处理或忽略后才放行。
- 前端审图摘要显示全局问题并提供“标为已处理”“忽略”操作。

1. **曲线与复杂线链读取**：圆弧、圆、椭圆、样条的原生/保真表示，网格和开放边界恢复、曲线复写；直边 LINE 线链恢复已完成，曲线在排板几何支持前仍必须阻塞自动确认。
2. **孔洞与嵌套加工几何**：将内环从审图发现提升为领域模型，并贯通排板、锯缝、限制区、DXF 输出与回读。
3. **标注归属深化**：房间/区域和材质分组规则、材质冲突、编号阅读顺序重排与多套标签模式尚未完成（板号包含归属已实现）。
4. **完整复检闭环**：图纸级问题确认/忽略/修正状态、重审历史、可点击预览模型、高亮问题 DXF 和修正后自动复检。
5. **画像运营**：项目画像注册、选择与置信度、画像候选/学习/排序，以及按客户图纸沉淀画像而不改写历史报告。
