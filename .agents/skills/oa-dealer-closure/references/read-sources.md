# 关户数据入口

按本次实际使用的数据源读取对应段落。凭据走已有私有配置，配置或接口不可用时记录实际错误及影响，不用旧样本填当前结果。真实数据、认证和完整账号不进入Skill或公开提交。

## OA

Python入口、环境和参数以项目README及`--help`为准。复用`apps.oa.approvals.sources.oa.build_api`及`load_source_policy()`：`pending_rows()`读取当前身份待办，`request_context(request_id)`取得表单和资源。实际节点通过现有官方SQL读取能力按申请ID核对；转发节点、`canEdit`和待办命中不能证明实际流转位置。

已核字段：`lcbh`流程编号、`gsdm`公司、`jxsdm`客户编码、`jxsmc`客户名称、`je`金额、`yetk`余额分支、`sftk`是否退款。当前选项为`yetk=0`有余额、`yetk=1`无余额，`sftk=0`是、`sftk=1`否；使用前核当前表单定义。当前余额0不自动将历史有余额退款单改成无余额单。

`dealer_closure_evidence.branch_context`冻结当前实际节点的字段填写职责及延期字段清单，原值仍在`form_snapshot.fields`中保留。按Skill第1节解释阶段性未知。

公开流程键为`dealer_closure`。collect将本次来源及提交上下文冻结到`dealer_closure_evidence`，审核Agent以此为准。正常审批与未阅转发批注分开：转发需唯一投递ID、原转发日志、批注按钮及实际节点；已阅转发不重复处理。写入前重新核对上下文，批注反馈回查原节点保持不变。

连接设置位于私有OA认证文件同目录的`dealer-closure.json`，要求普通文件、权限600。包含Doris解释器/连接模块路径，SAP解释器/SDK路径、正式环境标识和钥匙串服务，DMS正式基址。口令通过已有钥匙串取出，仅在子进程标准输入中传递，不保存到材料或命令行。配置缺失或读取失败不形成已完成意见。

私有配置中的冰柜确认须绑定申请、唯一投递ID、公司、客户、确认日期及依据；仅匹配本次投递时进入冻结事实。BI字段解释按[Skill第2节](../SKILL.md#2-取得本轮事实)，与个案业务确认分别记录。

## BI

复用已配置Doris只读连接；本机已有模块时可用`~/.config/doris/connect.py`的`connect()`。使用后关闭连接，保留全部科目行及批次。

```sql
SELECT month_id,company_code,cust_code,cust_name,
       cust_balance,cust_balance_display,remain_balance,
       ledger_account_control,ledger_account_name,pre_end_balance,
       gl_special_code,gl_special_balance,cust_status_credit,
       freezers_qty,three_financing_amt,no_subsidy_amt,create_date
FROM hive.dw.dwd_fin_cust_balance
WHERE company_code=%s AND cust_code=%s;
```

无余额单也保留原记录，不加`cust_balance<>0`。`create_date`是表批次，不是SAP业务截止时点的独立证明。

| 字段 | 用途 |
| --- | --- |
| `cust_balance` | 客户余额，多科目行可重复，不直接逐行相加。 |
| `cust_balance_display` | 余额显示，结合来源明细和聚合口径核对。 |
| `pre_end_balance` | 对应独立预提科目的余额。 |
| `gl_special_balance`、`gl_special_code` | 特别总账金额及标识，成对核对。 |
| `cust_status_credit` | 报表权限状态，必要时核实际冻结字段。 |
| `freezers_qty` | 免投冰柜台数，保留原值，按[Skill第2节](../SKILL.md#2-取得本轮事实)解释。 |
| `three_financing_amt`、`no_subsidy_amt` | 约定的融资和发货后补贴结果，已知历史覆盖问题另列。 |
| `remain_balance` | BI独立字段；映射未确认时不代替SAP下单剩余，不用于认定同客户账面余额错误。 |

不明粒度、期间和血缘写技术核对。查血缘定向读取实际生成任务及目标源记录；权限拒绝记所缺定义，不将候选SAP快照认作既定上游。

## 正式SAP

已核基准为`100.100.1.35 / P01 / sysnr01 / client600`，客户端为Production Client。连接后用`RFC_SYSTEM_INFO`、`T000`核环境；配置变化先取得正式依据，测试结果单独保存。

复用私有连接及RFC运行环境。额度业务接口会在 SAP 留查询日志，按已授权的关户采集入口调用。严格只读核查使用已冻结材料或独立的只读查询。真实关户 collect 会调用额度接口，验收时需允许其查询日志。预提取证使用只读数据源，`ZFI029S`是保存操作。

### 下单剩余和占单

从冻结的 `dealer_closure_evidence.sap.credit_limit` 核对 `ZSD_CRM_CREDITLIMIT_EXPORT` 的结果。使用 `remaining_order_limit` 列下单剩余额度，对应 `O_DKLIMK`。使用 `order_occupancy` 列占单，对应订单、交货、开票和合同四项合计。`O_OKLIMK` 是信用已用额。原始结果保留在 `response`。字段错误或客户未确认按技术读取失败处理；BI 另有口径的余额或额度单独列示。

接口按客户及 SAP 合并授信关系返回额度。成功回执可能标识付款方。合并授信结果可能过滤成功消息，冻结的付款方和组成员用于解释该结果。额度币种按冻结的信控范围 `SN01` 核对。比较公司账务时先核对是否同一范围。历史冻结材料按其当时的额度来源与规则核对。

客户账差异按公司/客户读完整`BSID`及适用期间`BSAD`，按`SHKZG`核借贷。特别总账核`UMSKZ`实际行项目，不能只用`SSOBL=0`替代。

### 预提及处理凭证

当前`ZFI029`对应`ZFRR04`。解释差异时读活动源码：已有实现从`BSIS`取总账，再以凭证、年度、行号读`BSEG-XREF1`，去空格、按客户补零关联。仅按客户往来`KUNNR`找不到该科目不证明预提0。

按原公司、科目及客户归属核完整余额，凭证回查使用精确主键，保留`BKPF-STBLG`冲销关系。跨科目同额或已冲销记录不抵消原余额。按活动源码解释`SHKZG`和`XNEGP`，避免重复反号；非未清项管理科目不以`AUGBL`空白单独断言未处理。

保留`RFC_READ_TABLE`请求、条数和完整性。到上限不视为完整；分页失败保留失败，再用可证明完整的单次索引或精确凭证批次。索引全部归属后才作全量余额结论，避免对聚簇明细无主键大范围扫描。

### 融资、实际发货和冻结

当前`ZFI060`对应`ZFRR08`，已有实现按回款类型、过账日、抬头和客户归属读取并排除冲销。复查以当前源码为准；期初导入汇总不证明旧明细已覆盖。

实际发货看本轮冻结的 `sap.queries.actual_deliveries`。现有查询按售达方 `KUNAG` 和实际出库日 `LIKP-WADAT_IST` 限定，从 2024 年初至 `sap.cutoff`，含截止日。交货行未按公司过滤。用交货单号 `VBELN` 关联本轮公司归属证据，核实售达方为本户。外层公司代码、收货方、付款方或查询完整标记均不能单独证明交货归属。

在已确认本公司本户、实际已出库的记录中取最晚有效出库日，不取计划日 `LFDAT`、列表末行或跨公司最大日。确认该日至审核截止日的记录覆盖完整，且能排除更晚的本户发货，才可列为最后发货日期。更晚记录归属不清时不能退取早一笔。空结果只说明所查范围未取得，继续核对本轮售达方、付款方及历史覆盖范围，不能推断从未发货。

`KNKK-CRBLB`信用冻结、`KNVV-AUFSD`订单冻结、`LIFSD`交货冻结、`KNB1-SPERR`过账冻结含义不同，分别核对，不用任一字段证明全部权限已锁。

## DMS

macOS 上，正式 DMS 的 HTTP IPv4 地址与虚拟网络路由冲突时，可在私有 `dealer-closure.json` 增加 `dms_egress` 对象。将 `interface` 设为已核对的公司网络接口名，`source_network` 设为该接口所在的公司 IPv4 网段（CIDR）。仅关户、调账及临时退款共用的 DMS `shareApi` 请求绑定该接口。连接后先核对实际源地址，再发送查询。绑定失败、网络不匹配或协议不适用时停止该查询，不回落到默认路由。删除整个 `dms_egress` 字段可恢复原网络行为。签署件文件服务和独立数据库连接沿用各自入口。

首次使用或接口变化时读[正式接口文档](https://klvcodtump.feishu.cn/docx/Jbl9dGZdQoJNV7xjJZXckVejnPg)，按其正式地址调用：

```text
POST {正式DMS基址}/api/v1/json/shareApi
Content-Type: application/json
{
  "interfaceTag": "queryLatestSignedBillByCustomerCode",
  "reqJson": "{\"customerCode\":\"目标客户编码\"}",
  "reqTime": 毫秒时间戳
}
```

| 需求 | 查询标签 |
| --- | --- |
| 最新已签对账单 | `queryLatestSignedBillByCustomerCode` |
| 退款申请书 | `queryLatestRefundApplyByCustomerCode` |
| 账户报备 | `queryPaymentAccountReportByCustomerCode` |
| 适用1+N合同 | `querySignedOneAddNContractByCustomerCode` |

核HTTP、业务成功标志、返回客户编码及文档状态枚举，保留最新月份和合同编号。对账单当前`contractStatus=4`为签署完成，其他合同按其实际状态定义，不能凭文件存在判签署。

最新已签查询只按客户请求。核对本轮返回的客户、公司主体 `contractSubject`、单号 `contractCode` 和账期 `yearAndMonth`。在本公司本户有效已签单中按账期取最新，排除未签、作废单，不按签署先后或列表顺序选单。公司信息缺失时核对同单其他冻结依据。归属未明、同月多单冲突或覆盖不足时保留已证实的账期和签署事实，不断言为本公司最新。成功查询无匹配仅说明本次未取得对应单据。附件引用不能证明已取得正文或期末数。

对本户退款书按客户、公司与合同编号关联 DMS 退款申请和合同头，读取冻结的 `dealer_closure_evidence.refund_signatures`。仅采信与本单退款书对应的记录，`contract_status=4` 且 `delete_status=1` 表示电子签署完成。有效合同明确处于未签或签署中时标未完成。合同不唯一、已删除、状态未知或旧版材料缺此字段，未取得其他确切依据时写电子签章待核。客户签署日期为空、查到文件或金额相同不能单独证明签章状态。查询技术失败按采集失败处理。

使用正式外部查询，不要求登录DMS门户。认可状态后，不因普通预览件无章要求补签。退款内容等确需文件时，优先用返回`fileUrl`或OA有效原件；前端预览路由不是唯一下载协议，某次空正文不证明整套签署失败。

`result=null`、状态缺失、账户未返回与技术失败分别记录。有有效OA原件或已核报备时保留实际来源，不由一个接口为空推导材料必缺。完整账号、身份证、电话及认证信息仅存私有证据。
