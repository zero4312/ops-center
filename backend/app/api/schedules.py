"""定时开关机策略。

定时任务存储在平台数据库（schedule_policies），由平台调度器直接调用云 API 执行，
阿里云与火山引擎行为一致，不依赖云厂商的编排产品。

cron 说明：标准 5 段（分 时 日 月 周），默认时区 Asia/Shanghai。
  例：0 9 * * 1-5  表示工作日每天 09:00
      0 20 * * *   表示每天 20:00
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from apscheduler.triggers.cron import CronTrigger
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import desc, func, or_, select
from sqlalchemy.orm import Session

from ..core.database import get_db
from ..models.models import Application, Resource, ScheduleLog, SchedulePolicy, SchedulePolicyAction
from ..services.executor import write_audit
from ..services.scheduler import sync_policy_jobs, trigger_policy_now
from .deps import client_ip, require_operator, require_readonly

router = APIRouter(prefix="/api/schedules", tags=["定时策略"])


class ActionIn(BaseModel):
    action: str = Field(..., description="start | stop")
    cron_expr: str = Field(..., description="5 段 cron：分 时 日 月 周")
    enabled: bool = True
    ordered: bool = True


class PolicyIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    action: str = Field("start", description="兼容旧版单动作；有 actions 时忽略")
    scope: str = Field("app", description="app | resource")
    target_app_id: int | None = None
    target_resource_ids: list[int] | None = None
    cron_expr: str = Field("* * * * *", description="兼容旧版单动作；有 actions 时忽略")
    timezone: str = "Asia/Shanghai"
    enabled: bool = True
    start_date: datetime | None = None
    end_date: datetime | None = None
    ordered: bool = True
    remark: str = ""
    actions: list[ActionIn] | None = None


class PolicyUpdate(BaseModel):
    name: str | None = None
    action: str | None = None
    scope: str | None = None
    target_app_id: int | None = None
    target_resource_ids: list[int] | None = None
    cron_expr: str | None = None
    timezone: str | None = None
    enabled: bool | None = None
    start_date: datetime | None = None
    end_date: datetime | None = None
    ordered: bool | None = None
    remark: str | None = None
    actions: list[ActionIn] | None = None


def _validate_cron(expr: str, tz: str) -> None:
    parts = (expr or "").split()
    if len(parts) != 5:
        raise HTTPException(400, "cron 表达式必须为 5 段：分 时 日 月 周")
    try:
        CronTrigger(minute=parts[0], hour=parts[1], day=parts[2],
                    month=parts[3], day_of_week=parts[4], timezone=tz or "Asia/Shanghai")
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"cron 表达式非法：{exc}") from exc


def _today_start_bj() -> datetime:
    """配置当天 00:00（北京时间），作为策略生效开始时间。

    平台内日期均以 naive datetime 存储、语义为 Asia/Shanghai 本地时间
    （与 end_date、CronTrigger 的 timezone 一致），故这里取北京时间当天零点。
    """
    bj = datetime.now(timezone(timedelta(hours=8)))
    return bj.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)


def _policy_out(db: Session, p: SchedulePolicy) -> dict:
    target_desc = ""
    if p.scope == "app" and p.target_app_id:
        app = db.get(Application, p.target_app_id)
        target_desc = app.name if app else f"app#{p.target_app_id}"
    elif p.scope == "resource":
        ids = p.target_resource_ids or []
        target_desc = f"{len(ids)} 个指定资源"

    # 动作列表：优先取子表；存量单动作策略无子表时回退主表字段
    if p.actions:
        actions_out = [{
            "id": a.id, "action": a.action,
            "action_label": "开机" if a.action == "start" else "节省关机",
            "cron_expr": a.cron_expr, "enabled": a.enabled, "ordered": a.ordered,
            "last_run_at": a.last_run_at, "next_run_at": a.next_run_at,
            "last_status": a.last_status, "last_task_id": a.last_task_id,
        } for a in p.actions]
    else:
        actions_out = [{
            "id": None, "action": p.action,
            "action_label": "开机" if p.action == "start" else "节省关机",
            "cron_expr": p.cron_expr, "enabled": True, "ordered": p.ordered,
            "last_run_at": p.last_run_at, "next_run_at": p.next_run_at,
            "last_status": p.last_status, "last_task_id": p.last_task_id,
        }]

    return {
        "id": p.id,
        "name": p.name,
        "action": p.action,
        "action_label": "开机" if p.action == "start" else "节省关机",
        "actions": actions_out,
        "scope": p.scope,
        "target_app_id": p.target_app_id,
        "target_resource_ids": p.target_resource_ids,
        "target_desc": target_desc,
        "cron_expr": p.cron_expr,
        "timezone": p.timezone,
        "enabled": p.enabled,
        "start_date": p.start_date,
        "end_date": p.end_date,
        "ordered": p.ordered,
        "last_run_at": p.last_run_at,
        "next_run_at": p.next_run_at,
        "last_status": p.last_status,
        "last_task_id": p.last_task_id,
        "remark": p.remark,
        "created_by": p.created_by,
        "created_at": p.created_at,
    }


@router.get("")
def list_policies(archived: bool = Query(False, description="true=只返回终止期限已过的归档策略；false=只返回未过期策略"),
                  page: int = Query(1, ge=1),
                  page_size: int = Query(200, ge=1, le=1000),
                  db: Session = Depends(get_db), _u=Depends(require_readonly)):
    """策略列表：按 archived 区分活跃/归档（以 end_date 与当前时间比较推导，无需额外字段）。

    归档策略 = end_date 非空且已过当前时间；活跃策略 = end_date 为空或未过期。
    """
    now = datetime.utcnow()
    q = select(SchedulePolicy)
    if archived:
        q = q.where(SchedulePolicy.end_date.isnot(None), SchedulePolicy.end_date <= now)
    else:
        q = q.where(or_(SchedulePolicy.end_date.is_(None), SchedulePolicy.end_date > now))
    total = len(db.scalars(q).all())
    rows = db.scalars(q.order_by(desc(SchedulePolicy.id))
                      .offset((page - 1) * page_size).limit(page_size)).all()
    return {
        "items": [_policy_out(db, p) for p in rows],
        "total": total, "page": page, "page_size": page_size,
    }


def _normalize_actions(actions: list[ActionIn] | None, fallback_action: str,
                       fallback_cron: str, fallback_ordered: bool, tz: str) -> list[dict]:
    """把请求里的动作列表规范化；为空时回退到旧版单动作字段。"""
    if actions:
        out = []
        for a in actions:
            if a.action not in ("start", "stop"):
                raise HTTPException(400, "action 只能是 start 或 stop")
            _validate_cron(a.cron_expr, tz)
            out.append({"action": a.action, "cron_expr": a.cron_expr,
                        "enabled": a.enabled, "ordered": a.ordered})
        return out
    # 兼容旧版：无 actions 时用主表单动作
    if fallback_action not in ("start", "stop"):
        raise HTTPException(400, "action 只能是 start 或 stop")
    _validate_cron(fallback_cron, tz)
    return [{"action": fallback_action, "cron_expr": fallback_cron,
             "enabled": True, "ordered": fallback_ordered}]


@router.post("", status_code=201)
def create_policy(body: PolicyIn, request: Request,
                  db: Session = Depends(get_db), user=Depends(require_operator)):
    if body.scope == "app" and not body.target_app_id:
        raise HTTPException(400, "scope=app 时必须指定 target_app_id")
    if body.scope == "resource" and not body.target_resource_ids:
        raise HTTPException(400, "scope=resource 时必须指定 target_resource_ids")

    acts = _normalize_actions(body.actions, body.action, body.cron_expr,
                              body.ordered, body.timezone)

    payload = body.model_dump(exclude={"actions"})
    # 生效开始 = 配置当天 00:00（北京时间），前端不提供开始日期输入
    payload["start_date"] = _today_start_bj()
    # 主表保留第一个动作的镜像（兼容回退与列表展示）
    payload["action"] = acts[0]["action"]
    payload["cron_expr"] = acts[0]["cron_expr"]
    payload["ordered"] = acts[0]["ordered"]
    p = SchedulePolicy(**payload, created_by=user.username)
    db.add(p)
    db.flush()
    for a in acts:
        db.add(SchedulePolicyAction(policy_id=p.id, **a))
    db.commit()

    sync_policy_jobs()
    desc = "、".join(("开机" if a["action"] == "start" else "关机") + "@" + a["cron_expr"] for a in acts)
    write_audit(db, user.username, "create_policy", p.name, desc, client_ip(request))
    return {"id": p.id, "message": "定时策略已创建"}


@router.put("/{policy_id}")
def update_policy(policy_id: int, body: PolicyUpdate, request: Request,
                  db: Session = Depends(get_db), user=Depends(require_operator)):
    p = db.get(SchedulePolicy, policy_id)
    if p is None:
        raise HTTPException(404, "策略不存在")

    data = body.model_dump(exclude_unset=True, exclude={"actions"})
    new_actions = body.actions
    if new_actions is not None:
        acts = _normalize_actions(new_actions, p.action, p.cron_expr,
                                  p.ordered, data.get("timezone", p.timezone))
    else:
        acts = None

    if "cron_expr" in data:
        _validate_cron(data["cron_expr"], data.get("timezone", p.timezone))
    if "action" in data and data["action"] not in ("start", "stop"):
        raise HTTPException(400, "action 只能是 start 或 stop")

    for k, v in data.items():
        setattr(p, k, v)

    if acts is not None:
        # 替换动作列表（含运行状态一并重置，新调度周期重新计算）
        for old in list(p.actions):
            db.delete(old)
        db.flush()
        for a in acts:
            db.add(SchedulePolicyAction(policy_id=p.id, **a))
        # 同步主表镜像为第一个动作
        p.action = acts[0]["action"]
        p.cron_expr = acts[0]["cron_expr"]
        p.ordered = acts[0]["ordered"]

    db.commit()

    sync_policy_jobs()
    write_audit(db, user.username, "update_policy", p.name, "", client_ip(request))
    return {"message": "已更新"}


class CloneIn(BaseModel):
    name: str | None = Field(None, description="新任务名称；留空自动追加「(副本)」")
    start_date: datetime | None = None
    end_date: datetime | None = None
    actions: list[ActionIn] | None = Field(None, description="新的执行时间；不传则沿用原动作时间")


@router.post("/{policy_id}/clone", status_code=201)
def clone_policy(policy_id: int, body: CloneIn, request: Request,
                 db: Session = Depends(get_db), user=Depends(require_operator)):
    """复制（归档）任务：复刻动作与目标实例，只改执行时间与终止期限，新任务直接启用。"""
    src = db.get(SchedulePolicy, policy_id)
    if src is None:
        raise HTTPException(404, "策略不存在")

    # 动作来源：优先请求里传入的新时间，否则沿用原任务动作
    if body.actions:
        acts = _normalize_actions(body.actions, src.action, src.cron_expr,
                                  src.ordered, src.timezone)
    elif src.actions:
        acts = [{
            "action": a.action, "cron_expr": a.cron_expr,
            "enabled": a.enabled, "ordered": a.ordered,
        } for a in src.actions]
    else:
        acts = [{
            "action": src.action, "cron_expr": src.cron_expr,
            "enabled": True, "ordered": src.ordered,
        }]

    new_name = body.name or (src.name + "(副本)")
    payload = {
        "name": new_name,
        "action": acts[0]["action"],
        "cron_expr": acts[0]["cron_expr"],
        "scope": src.scope,
        "target_app_id": src.target_app_id,
        "target_resource_ids": src.target_resource_ids,
        "timezone": src.timezone,
        "enabled": True,
        "start_date": _today_start_bj(),
        "end_date": body.end_date,
        "ordered": acts[0]["ordered"],
        "remark": src.remark,
    }
    p = SchedulePolicy(**payload, created_by=user.username)
    db.add(p)
    db.flush()
    for a in acts:
        db.add(SchedulePolicyAction(policy_id=p.id, **a))
    db.commit()

    sync_policy_jobs()
    desc = f"复制自策略#{src.id}（{src.name}）"
    write_audit(db, user.username, "clone_policy", new_name, desc, client_ip(request))
    return {"id": p.id, "message": f"已复制任务：{new_name}"}


@router.delete("/{policy_id}")
def delete_policy(policy_id: int, request: Request,
                  db: Session = Depends(get_db), user=Depends(require_operator)):
    p = db.get(SchedulePolicy, policy_id)
    if p is None:
        raise HTTPException(404, "策略不存在")
    name = p.name
    db.delete(p)
    db.commit()

    sync_policy_jobs()
    write_audit(db, user.username, "delete_policy", name, "", client_ip(request))
    return {"message": f"已删除策略 {name}"}


@router.post("/{policy_id}/toggle")
def toggle_policy(policy_id: int, request: Request,
                  db: Session = Depends(get_db), user=Depends(require_operator)):
    p = db.get(SchedulePolicy, policy_id)
    if p is None:
        raise HTTPException(404, "策略不存在")
    p.enabled = not p.enabled
    db.commit()

    sync_policy_jobs()
    write_audit(db, user.username, "toggle_policy", p.name,
                "启用" if p.enabled else "停用", client_ip(request))
    return {"enabled": p.enabled, "message": "已" + ("启用" if p.enabled else "停用")}


@router.post("/{policy_id}/run")
def run_policy_now(policy_id: int, request: Request, action_id: int | None = Query(None),
                   db: Session = Depends(get_db), user=Depends(require_operator)):
    """立即执行一次指定动作（不改变原调度计划）。"""
    p = db.get(SchedulePolicy, policy_id)
    if p is None:
        raise HTTPException(404, "策略不存在")

    task_id = trigger_policy_now(policy_id, action_id)
    if task_id is None:
        raise HTTPException(400, "策略未匹配到可操作资源")

    write_audit(db, user.username, "run_policy_now", p.name,
                f"生成任务 #{task_id}", client_ip(request))
    return {"task_id": task_id, "message": "已立即触发"}


@router.get("/logs")
def list_logs(page: int = Query(1, ge=1),
              page_size: int = Query(20, ge=1, le=1000),
              db: Session = Depends(get_db), _u=Depends(require_readonly)):
    """最近执行记录，按 id 倒序分页（每页默认 20 条）。"""
    total = db.scalar(select(func.count()).select_from(ScheduleLog)) or 0
    rows = db.scalars(select(ScheduleLog).order_by(desc(ScheduleLog.id))
                      .offset((page - 1) * page_size).limit(page_size)).all()
    return {
        "items": [{
            "id": r.id, "policy_id": r.policy_id, "policy_name": r.policy_name,
            "task_id": r.task_id, "fired_at": r.fired_at, "status": r.status,
            "total": r.total, "succeed": r.succeed, "failed": r.failed,
            "skipped": r.skipped, "message": r.message,
        } for r in rows],
        "total": total, "page": page, "page_size": page_size,
    }
