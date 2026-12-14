from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Mapping


WRITE_KEYWORD_RE = re.compile(r"\b(insert|update|delete|drop|alter|truncate|merge|call|execute|grant|revoke|create)\b", re.I)


@dataclass(frozen=True)
class RenderedSqlQuery:
    query_id: str
    sql: str
    params: dict[str, Any]
    max_rows: int
    timeout_sec: int


@dataclass(frozen=True)
class SqlTemplate:
    name: str
    purpose: str
    sql: str
    params: tuple[str, ...]
    max_rows: int
    timeout_sec: int

    def render(self, values: Mapping[str, Any]) -> RenderedSqlQuery:
        missing = [name for name in self.params if name not in values]
        if missing:
            raise ValueError(f"缺少 SQL 参数: {', '.join(missing)}")
        extra = sorted(set(values) - set(self.params))
        if extra:
            raise ValueError(f"未知 SQL 参数: {', '.join(extra)}")
        sql = validate_readonly_sql(self.sql)
        return RenderedSqlQuery(
            query_id=self.name,
            sql=sql,
            params={name: values[name] for name in self.params},
            max_rows=self.max_rows,
            timeout_sec=self.timeout_sec,
        )


def validate_readonly_sql(sql: str) -> str:
    normalized = sql.strip()
    if not normalized:
        raise ValueError("SQL 模板不能为空")
    if ";" in normalized.rstrip(";"):
        raise ValueError("SQL 模板只允许单条只读语句")
    lowered = normalized.lstrip().lower()
    if not (lowered.startswith("select") or lowered.startswith("with")):
        raise ValueError("SQL 模板只允许 SELECT/WITH 只读查询")
    if WRITE_KEYWORD_RE.search(normalized):
        raise ValueError("SQL 模板只读校验失败，包含写入关键字")
    return normalized.rstrip(";")


SQL_TEMPLATES: dict[str, SqlTemplate] = {
    "prediction_finance_tail_links": SqlTemplate(
        name="prediction_finance_tail_links",
        purpose="绑定当前申请穷尽正常流程出口，核对未知末段的人员范围及子流程配置",
        sql="""
            select r.requestid, r.workflowid, l.id as linkid,
                   l.nodeid, s.nodename as node_name, sf.nodetype as node_type, s.isend as node_isend,
                   l.destnodeid, d.nodename as destnode_name,
                   df.nodetype as destnode_type, d.isend as destnode_isend,
                   l.isreject, l.customworkflowid,
                   (select count(*) from ecology.workflow_subwfset w
                    where w.mainworkflowid=r.workflowid
                      and (w.triggernodeid is null or w.triggernodeid<>:archive_node_id)) as subworkflow_count,
                   (select count(*) from ecology.workflow_subwfset w
                    where w.mainworkflowid=r.workflowid
                      and w.triggernodeid=:archive_node_id) as archive_subworkflow_count
            from ecology.workflow_requestbase r
            join ecology.workflow_nodelink l on l.workflowid=r.workflowid
            left join ecology.workflow_nodebase s on s.id=l.nodeid
            left join ecology.workflow_nodebase d on d.id=l.destnodeid
            left join ecology.workflow_flownode sf on sf.workflowid=r.workflowid and sf.nodeid=l.nodeid
            left join ecology.workflow_flownode df on df.workflowid=r.workflowid and df.nodeid=l.destnodeid
            where r.requestid=:request_id and (l.isreject is null or l.isreject <> '1')
            order by l.id
        """,
        params=("request_id", "archive_node_id"), max_rows=256, timeout_sec=5,
    ),
    "prediction_terminal_loop_links": SqlTemplate(
        name="prediction_terminal_loop_links",
        purpose="核对同一申请末端重复节点的全部正常出口，仅证明重复或归档的拓扑范围",
        sql="""
            select r.requestid, l.nodeid, l.destnodeid, l.isreject, l.customworkflowid,
                   n.isend, f.nodetype as node_type
            from ecology.workflow_requestbase r
            join ecology.workflow_nodelink l on l.workflowid=r.workflowid
            left join ecology.workflow_nodebase n on n.id=l.destnodeid
            left join ecology.workflow_flownode f on f.workflowid=r.workflowid and f.nodeid=l.destnodeid
            where r.requestid=:request_id and l.nodeid=:node_id
              and (l.isreject is null or l.isreject <> '1')
            order by l.id
        """,
        params=("request_id", "node_id"), max_rows=3, timeout_sec=5,
    ),
    "dealer_closure_history": SqlTemplate(
        name="dealer_closure_history",
        purpose="按关户申请读取历史意见并保留文本完整性依据",
        sql="""
            select l.logid, l.requestid, l.nodeid, l.logtype,
                   l.operator as operator_id, l.operatedate, l.operatetime,
                   length(l.remark) as remark_length,
                   dbms_lob.substr(l.remark, 4000, 1) as remark
            from ecology.workflow_requestlog l
            join ecology.workflow_requestbase r on r.requestid=l.requestid
            where r.workflowid=195127 and l.requestid=:request_id
            order by l.logid
        """,
        params=("request_id",), max_rows=1001, timeout_sec=10,
    ),
    "dealer_closure_forward_log": SqlTemplate(
        name="dealer_closure_forward_log",
        purpose="按本次关户投递的节点和接收时点核对唯一原转发日志",
        sql="""
            select l.logid, l.operator as operator_id
            from ecology.workflow_requestlog l
            where l.requestid = :request_id and l.nodeid = :node_id
              and l.operatedate = :received_date and l.operatetime = :received_time
              and l.logtype = '7'
        """,
        params=("request_id", "node_id", "received_date", "received_time"), max_rows=2, timeout_sec=5,
    ),
    "dealer_closure_feedback_logs": SqlTemplate(
        name="dealer_closure_feedback_logs",
        purpose="按当前用户、节点和提交开始时点核对关户批注原文",
        sql="""
            select l.logid, l.operator as operator_id, l.nodeid,
                   l.operatedate, l.operatetime, length(l.remark) as remark_length,
                   dbms_lob.substr(l.remark, 4000, 1) as remark
            from ecology.workflow_requestlog l
            where l.requestid = :request_id and l.nodeid = :node_id
              and l.operator = :operator_id
              and (l.operatedate > :started_date or
                   (l.operatedate = :started_date and l.operatetime >= :started_time))
            order by l.logid desc
        """,
        params=("request_id", "node_id", "operator_id", "started_date", "started_time"), max_rows=20, timeout_sec=5,
    ),
    "dealer_closure_branch_fields": SqlTemplate(
        name="dealer_closure_branch_fields",
        purpose="按关户申请冻结当前实际节点的分支字段填写职责",
        sql="""
            select r.currentnodeid, b.fieldname, f.isedit, f.ismandatory
            from ecology.workflow_requestbase r
            join ecology.workflow_base w on w.id = r.workflowid
            join ecology.workflow_billfield b on b.billid = w.formid
            join ecology.workflow_nodeform f on f.nodeid = r.currentnodeid and f.fieldid = b.id
            where r.requestid = :request_id and r.workflowid = '195127'
              and b.fieldname in ('yetk', 'sftk') and b.viewtype = 0
            order by b.fieldname
        """,
        params=("request_id",), max_rows=3, timeout_sec=5,
    ),
    "dealer_closure_current_node": SqlTemplate(
        name="dealer_closure_current_node",
        purpose="按关户申请精确读取实际流程节点",
        sql="""
            select r.requestid, r.currentnodeid, r.currentnodetype, n.nodename
            from ecology.workflow_requestbase r
            left join ecology.workflow_nodebase n on n.id = r.currentnodeid
            where r.requestid = :request_id and r.workflowid = '195127'
        """,
        params=("request_id",), max_rows=2, timeout_sec=5,
    ),
    "dealer_finance_current_node": SqlTemplate(
        name="dealer_finance_current_node",
        purpose="按申请及流程读取经销商临时退款或调账的实际节点",
        sql="""
            select r.requestid, r.workflowid, r.currentnodeid, r.currentnodetype, n.nodename
            from ecology.workflow_requestbase r
            left join ecology.workflow_nodebase n on n.id = r.currentnodeid
            where r.requestid = :request_id and r.workflowid = :workflow_id
        """,
        params=("request_id", "workflow_id"), max_rows=2, timeout_sec=5,
    ),
    "dealer_finance_history": SqlTemplate(
        name="dealer_finance_history",
        purpose="保留指定临时退款或调账归档单原审批时点的意见",
        sql="""
            select l.logid, l.requestid, l.nodeid, l.logtype,
                   l.operatedate, l.operatetime, length(l.remark) as remark_length, l.remark
            from ecology.workflow_requestlog l
            join ecology.workflow_requestbase r on r.requestid = l.requestid
            where r.workflowid = :workflow_id and l.requestid = :request_id
            order by l.logid
        """,
        params=("request_id", "workflow_id"), max_rows=1001, timeout_sec=10,
    ),
    "overseas_invoice_attachment_fields": SqlTemplate(
        name="overseas_invoice_attachment_fields",
        purpose="按当前海外采购流程与精确明细身份核对上传发票空值",
        sql="""
            select m.requestid, d.id as detail_id, d.scfp
            from ecology.formtable_main_1295 m
            join ecology.formtable_main_1295_dt1 d on d.mainid = m.id
            where m.requestid = :request_id
              and d.id = :detail_id
              and rownum <= 2
        """,
        params=("request_id", "detail_id"),
        max_rows=2,
        timeout_sec=5,
    ),
    "small_marketing_fee_attachment_fields": SqlTemplate(
        name="small_marketing_fee_attachment_fields",
        purpose="按当前小额市场费用流程与精确明细身份核对附件及发票引用空值",
        sql="""
            select m.requestid, d.id as detail_id, d.fj, d.glfp
            from ecology.formtable_main_568 m
            join ecology.formtable_main_568_dt1 d on d.mainid = m.id
            where m.requestid = :request_id
              and d.id = :detail_id
              and rownum <= 2
        """,
        params=("request_id", "detail_id"),
        max_rows=2,
        timeout_sec=5,
    ),
    "tpm_small_marketing_fee_attachment_fields": SqlTemplate(
        name="tpm_small_marketing_fee_attachment_fields",
        purpose="按当前TPM流程与精确明细身份核对附件及发票引用空值",
        sql="""
            select m.requestid, d.id as detail_id, d.fj, d.glfp
            from ecology.formtable_main_912 m
            join ecology.formtable_main_912_dt1 d on d.mainid = m.id
            where m.requestid = :request_id
              and d.id = :detail_id
              and rownum <= 2
        """,
        params=("request_id", "detail_id"),
        max_rows=2,
        timeout_sec=5,
    ),
    "general_expense_attachment_fields": SqlTemplate(
        name="general_expense_attachment_fields",
        purpose="按当前一般费用流程与精确明细身份核对附件及发票引用空值",
        sql="""
            select m.requestid, d.id as detail_id, d.scfj, d.fj, d.glfp
            from ecology.formtable_main_569 m
            join ecology.formtable_main_569_dt1 d on d.mainid = m.id
            where m.requestid = :request_id
              and d.id = :detail_id
              and rownum <= 2
        """,
        params=("request_id", "detail_id"),
        max_rows=2,
        timeout_sec=5,
    ),
    "tpm_zero_byte_attachment": SqlTemplate(
        name="tpm_zero_byte_attachment",
        purpose="核对零字节 TPM 附件的申请、明细、文档和文件归属",
        sql="""
            select m.requestid, d.id as detail_id, di.docid, i.imagefileid, i.filesize
            from ecology.imagefile i
            join ecology.docimagefile di on di.imagefileid = i.imagefileid
            join ecology.formtable_main_912_dt1 d
              on instr(',' || replace(d.fj, ' ', '') || ',', ',' || to_char(di.docid) || ',') > 0
            join ecology.formtable_main_912 m on m.id = d.mainid
            where m.requestid = :request_id and i.imagefileid = :file_id
              and rownum <= 2
        """,
        params=("request_id", "file_id"),
        max_rows=2,
        timeout_sec=5,
    ),
    "workflow_attachment_document": SqlTemplate(
        name="workflow_attachment_document",
        purpose="按当前流程与文件的明确共享关联定位唯一文档",
        sql="""
            select docid, imagefileid
            from (
                select distinct d.docid, d.imagefileid
                from ecology.docimagefile d
                where d.imagefileid = :file_id
                  and exists (
                      select 1 from ecology.workflow_docshareinfo s
                      where s.docid = d.docid
                        and s.requestid = :request_id
                  )
            )
            where rownum <= 2
        """,
        params=("request_id", "file_id"),
        max_rows=2,
        timeout_sec=5,
    ),
    "document_ofd_attachment": SqlTemplate(
        name="document_ofd_attachment",
        purpose="核对关联发票文档唯一的 OFD 附件身份",
        sql="""
            select d.docid, d.imagefileid, d.imagefilename, d.isextfile,
                   d.docfiletype, m.doctype
            from ecology.docimagefile d
            join ecology.docdetail m on m.id = d.docid
            where d.docid = :document_id
              and rownum <= 2
        """,
        params=("document_id",),
        max_rows=2,
        timeout_sec=5,
    ),
    "workflow_request_by_mark": SqlTemplate(
        name="workflow_request_by_mark",
        purpose="按业务流程编号精确定位唯一 OA requestId",
        sql="""
            select requestid,
                   requestmark
            from ecology.workflow_requestbase
            where requestmark = :request_mark
              and rownum <= 2
        """,
        params=("request_mark",),
        max_rows=2,
        timeout_sec=5,
    ),
    "travel_job_level": SqlTemplate(
        name="travel_job_level",
        purpose="差旅出差住宿天数校验：按报销人职级ID查询职务类别和职务名称",
        sql="""
            select id,
                   zwlb,
                   zwmc,
                   sfqy
            from ecology.uf_zwjbnew
            where id = :job_level_id
              and rownum <= 2
        """,
        params=("job_level_id",),
        max_rows=2,
        timeout_sec=5,
    ),
    "travel_responsible_regions": SqlTemplate(
        name="travel_responsible_regions",
        purpose="差旅跨区域带车校验：查询人员备案/费用报销人员信息负责区域 fzqy",
        sql="""
            select source_table,
                   requestid,
                   lcbh,
                   sqr,
                   sqrq,
                   fzqy
            from (
                select source_table,
                       requestid,
                       lcbh,
                       sqr,
                       sqrq,
                       fzqy
                from (
                    select 'formtable_main_589' as source_table,
                           requestid,
                           lcbh,
                           sqr,
                           sqrq,
                           fzqy
                    from ecology.formtable_main_589
                    where fzqy is not null
                      and sqr = :person_id
                    union all
                    select 'formtable_main_941' as source_table,
                           requestid,
                           lcbh,
                           sqr,
                           sqrq,
                           fzqy
                    from ecology.formtable_main_941
                    where fzqy is not null
                      and sqr = :person_id
                )
                order by sqrq desc
            )
            where rownum <= 20
        """,
        params=("person_id",),
        max_rows=20,
        timeout_sec=5,
    ),
}


def render_query(name: str, params: Mapping[str, Any]) -> RenderedSqlQuery:
    template = SQL_TEMPLATES.get(name)
    if template is None:
        raise ValueError(f"未知 SQL 模板: {name}")
    return template.render(params)
