# 附件文字读取

图片通过现有 DeepSeek HTTP API 识别，报告标记 `source=deepseek`。凭据通过 `OA_REVIEW_API_KEY` 或现有私有 OA 配置读取，不放进命令参数、材料或 SQLite。

```bash
bash .codex/python.sh -m apps.oa.materials recognize \
  --material-file "$OA_MATERIAL_FILE"
```

`OA_MATERIAL_FILE` 使用本单 collect 返回的冻结材料路径。默认在该材料版本目录的 `recognitions/<新标识>/` 保存结果，每次读取使用新目录；需要指定位置时，传 `--output-dir` 指向本单材料版本下尚不存在的子目录。旧报告和原件保留供本次核对。只有处理独立图片时才使用可重复的 `--file /absolute/path/page.png`；该输入使用临时资源编号，不能使用真实附件定向参数，保存观察前须对应到原附件。

读取 `collect` 返回的整份冻结材料时，使用 `--material-file /absolute/path/material.json`。`prepared.structured_contents` 的完整解析内容直接交给审核 Agent，报告标记 `source=parser`，保留原始文本、定位和子资源归属，不发送 DeepSeek。全部准备图片仍按现有流程识别，包括已有解析文字的 PDF 图片。只有文本的输入不需要 API key。该参数与单文件输入择一使用。

定向复读冻结材料时，从原完整识别报告选取目标 `part`，把 `report.parts[].resource_id` 传给 `--resource-id`，把同一项的 `page_number` 传给 `--page`。`prepared_resource_id` 标识准备子资源，不能用作该选择器；压缩包内页面仍使用报告中的父附件 `resource_id`。只传附件 ID 时读取该资源的图片和解析正文，加页码时只读选中图片页。工具先生成完整定位再筛选，保留原 `part_id`、`evidence_ref`、`prepared_resource_id`、页码和父附件归属。页码依赖附件 ID；无效参数或目标不存在时报错。

```bash
bash .codex/python.sh -m apps.oa.materials recognize \
  --material-file /absolute/path/material.json \
  --resource-id attachment-1 --page 2 \
  --region 100 200 900 600 --rotate 90 \
  --output-dir "$(dirname "$OA_MATERIAL_FILE")/recognitions/new-reread-directory"
```

`--region x0 y0 x1 y1` 按原图像素坐标局部复读，选中内容必须是唯一图片页，文本不参与裁剪。定向报告的 `coverage` 分别为 `selected_resource`、`selected_page` 或 `image_region`；局部完成只表示选中内容已读，不能记为整份材料完成。默认仍读取整份材料。工具只读取并发送选中内容，原件、冻结材料和旧报告均保留。每次复读使用新的输出目录。

图片方向不正确时，使用 `--rotate 90`、`--rotate 180` 或 `--rotate 270` 顺时针旋转阅读副本，默认 `--rotate 0`。API 对应 `recognize(..., rotate=90)`。该选项适用于 `--file` 和 `--material-file` 的图片页，文本保持原样；原件和冻结材料均不覆盖。旋转副本只用于识别请求，报告中的 `rotate` 记录角度，`source_image_path` 指向旋转前的图片页，`resource_id`、`prepared_resource_id` 和 `page_number` 保留原附件及准备页定位。

PNG 的 `zTXt` 压缩方式误写为字符 `"0"` 时，识别入口会在内存阅读副本中纠正该字节及对应 CRC。原件、冻结材料和像素分块保持原样；整图、局部、旋转及分块读取共用该处理。报告在对应 `parts[].image_normalization` 记录修正类型、原始图片与阅读副本的 SHA256，原有资源 ID、页码及 `content_sha256` 仍指向原件。分块校验不通过、文件截断、其他压缩方式、像素无法解码或文字解压超过既有限额时，不通过此兼容处理放行。

多帧图片不支持非零旋转，包括动画 GIF、WebP。工具按图片实际帧数判断，返回 `status=failed` 和 `error_code=attachment_multiframe_rotation_unsupported`，表示“不支持多帧旋转”，不发送仅保留首帧的副本。该限制同样适用于 `--region`；默认 `--rotate 0` 保持现有读取行为，局部复读仍只支持单帧图片。

同时提供 `--region` 与 `--rotate` 时，先按原图像素坐标裁剪，再旋转裁剪副本。报告中的 `region`、`source_image_size` 和 `image_tiles[].box` 仍对应原图，覆盖范围仍为 `image_region`。超大图也先按原图分块，再旋转各分区；旋转不扩大读取范围，不改变原有 coverage 含义。

需要在长识别过程中取得报告路径时，为 `recognize` 添加 `--progress`。首次原子保存后立即向 stderr 输出一行 JSON，后续每次保存继续输出紧凑进度；stdout 仍只有原来的最终 JSON，退出码保持不变。API 对应 `recognize(..., on_progress=callback)`，回调在每次报告保存后收到同一摘要。显式输出目录与默认新目录均适用。

```bash
bash .codex/python.sh -m apps.oa.materials recognize \
  --material-file "$OA_MATERIAL_FILE" --progress
bash .codex/python.sh -m apps.oa.materials progress /absolute/path/recognition.json
```

`progress` 只读现有报告，不请求模型或 OA，不创建目录或恢复识别。摘要提供 `status`、`report_file`、`completed_parts`、`planned_parts`、`coverage`、`selection`，失败时提供 `error_code` 和可用的 `failed_part` 定位，不输出识别正文、提示词或凭据。读取计划尚未生成及不含计划的旧报告中，`planned_parts` 为 null。完成计数来自已原子保存的 `parts`；全部部分保存后仍需通过输入复验，状态才会成为 `complete`。定向或局部识别完成保留原覆盖范围；官方无附件显示 `skipped` 和 `reason=official_no_attachments`。不存在、无效或不可读报告返回明确失败，查询命令成功读取有效报告返回 0，报告本身的识别状态另看 `status`。

`recognize` 的最终 stdout 是紧凑 JSON，不含逐页/分区正文。已生成报告时，摘要包含状态、`report_file`、数字类型的 `parts` 数量、覆盖范围、选择范围、补充观察路径及失败原因；启动失败时可能只有 `status` 和 `error_code`，按实际返回报告失败，不编造文件路径。主 Agent 直接接管这份摘要；需要保存 stdout 时，使用 `tee` 同时保存并返回摘要，配合 `pipefail` 保留识别失败的退出码，使失败诊断仍可交回而后续依赖操作停止。完整逐页/分区回答和来源由审核 Agent 从报告文件完整读取，主线程不追加查询已经接管的相同状态和路径。

使用 `--material-file` 生成的报告携带真实附件 ID，压缩包内页面归属于原压缩包，重复页面分别保留各附件归属。将整份原始报告与意见一起保存，SQLite 自动按附件 ID、定位和实际来源记录内容；无 `source` 的旧报告仍按 `deepseek` 处理，历史数据保持原样：

```bash
bash .codex/python.sh -m apps.oa.approvals --root "${OA_RUNTIME_ROOT:?}" deliver --task-id "$OA_TASK_ID" \
  --agent-id "$OA_REVIEW_AGENT_ID" --material-file "$OA_MATERIAL_FILE" \
  --material-sha256 "$OA_MATERIAL_SHA256" --review-file /absolute/path/review.json \
  --opinion-file /absolute/path/opinion.txt \
  --recognition-file /absolute/path/recognition.json
```

定向读取同时生成 `recognition.json` 和 `observations.json`，返回 `observations_file`。观察保留真实附件 ID、原定位、实际来源、内容、区域/角度及报告路径和问题等来源信息，不同区域或角度可以区分。通过 `deliver --observations-file /absolute/path/new-reread-directory/observations.json` 将复读结果作为补充保存，原始整份报告继续通过 `--recognition-file` 提供。直接原图观察由审核 Agent 实际查看后补充，工具不会生成这种观察。

上述入口只保存本地交付，成功后再按当前授权调用 preview 或 submit；已保存识别不能单独替换。派发审核前的完整识别同时通过 `dispatch-review --recognition-file` 绑定。只读识别工具不访问 OA、不提交意见，识别文字不是权威主数据，也不证明材料属于当前费用。

新材料的 `attachment_presence.status=confirmed_empty` 及 `evidence_refs` 记录官方附件来源已完整取得且无可下载附件。工具据此返回 `status=skipped`、`reason=official_no_attachments`，不调用模型；该结果仅结束附件识别，业务审核仍按[证据阅读规则](../../.agents/skills/oa-finance-preaudit/references/observation-contract.md#全页覆盖门禁)完整读取表单、明细及页面业务资料。空的资源或准备页列表本身不能证明无附件；采集/解析失败、声明附件未取得、准备不完整仍报告失败，历史材料沿用原有处理。

超大图按原像素分块识别，记录各分区坐标。原件不缩放覆盖，全部分区完成才表示该页识别完成；局部失败和视频未读取明确保留。高影响金额、主体、日期、里程等读数不稳定时定向复读，仍不能确定则在业务意见中说明缺口。

模型因输出长度上限截断时，入口在原预算内对该页或分区进行有界细分，丢弃截断正文，保留 `truncated_responses` 诊断及原图坐标。全部子分区读取完成才记为该页完成；达到细分边界、预算耗尽或任一子分区失败时仍报告失败，已完成分区保留在失败报告中。其他 API 错误不触发此细分。定向区域继续只代表该区域覆盖。

超时、临时 DNS 错误、连接中断及可重试的 HTTP 错误在本次识别预算内重发失败的同一页或分区一次。证书、权限、选择校验和原件变化按实际错误结束。服务要求等待超过本次短暂重试窗口时保留失败回执。完整报告的 `request_failures` 记录请求定位、尝试次数、脱敏原因和可用的 HTTP 状态，`last_request_failure` 在 CLI 与进度摘要提供最后一次请求失败。失败后已完成的页面继续保留，定向报告恢复成功后仍只覆盖所选范围。

财务图片按[证据规则](../../.agents/skills/oa-finance-preaudit/references/observation-contract.md)读取，其他流程按当前匹配规则决定是否直接观察原图。压缩阅读副本见[图片压缩](image-compression.md)。
