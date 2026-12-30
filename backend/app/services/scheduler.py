"""定时调度服务（APScheduler）。

设计要点：
- 定时任务存储在平台数据库（schedule_policies 表 + APScheduler 的 job 表）；
- 阿里云与火山引擎统一由平台直接调用云 API 执行，不依赖云厂商编排产品，
  两个云行为完全一致，运维无感知；
- 单实例部署，APScheduler 与 FastAPI 同进程。**uvicorn --workers 必须为 1**，
  否则每个 worker 各起一份调度器，任务会被重复执行；
- misfire_grace_time=3600：服务重启期间错过的任务，在 1 小时内补执行一次。
"""
from __future__ import annotations

import atexit
import json
import logging
from datetime import datetime, timezone, timedelta

from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select

from ..core.config import settings
from ..core.database import SessionLocal, engine
from ..models.models import (
    Application, ItemStatus, OperationTask, Resource, ScheduleLog, SchedulePolicy,
    SchedulePolicyAction, SystemSetting, TaskItem, TaskStatus, utcnow,
)

logger = logging.getLogger("opscenter.scheduler")

_scheduler: BackgroundScheduler | None = None

JOB_PREFIX = "policy_"
SYNC_JOB_ID = "resource_auto_sync"


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ---------------------------------------------------------------------------
# 任务执行体
# ---------------------------------------------------------------------------
def _run_policy(policy_id: int, action_id: int | None = None) -> None:
    """定时策略触发：组装资源清单并执行指定动作（多动作任务的单个动作）。

    action_id 为空时回退到主表单动作（兼容存量单动作策略）。
    """
    from .executor import create_task  # 延迟导入，避免循环依赖

    db: Session = SessionLocal()
    try:
        policy = db.get(SchedulePolicy, policy_id)
        if policy is None or not policy.enabled:
            logger.warning("策略 %s 不存在或已禁用，跳过", policy_id)
            return

        # 生效范围检查：未到开始时间不执行；已过失效时间跳过并自动停用
        now_utc = datetime.utcnow()
        if policy.start_date and now_utc < policy.start_date:
            logger.info("策略 %s 尚未到生效开始时间，跳过", policy.name)
            return
        if policy.end_date and now_utc > policy.end_date:
            logger.warning("策略 %s 已过失效时间，跳过并自动停用", policy.name)
            policy.enabled = False
            db.commit()
            return

        # 确定动作：优先子表指定动作，否则回退主表单动作
        action_obj = None
        if action_id is not None:
            action_obj = db.get(SchedulePolicyAction, action_id)
        if action_obj is not None:
            action = action_obj.action
            ordered = action_obj.ordered
            if not action_obj.enabled:
                logger.info("策略 %s 动作 %s 已禁用，跳过", policy.name, action_obj.id)
                return
        else:
            action = policy.action
            ordered = policy.ordered

        resources = _resolve_policy_resources(db, policy)
        if not resources:
            logger.info("策略 %s 命中 0 个资源，跳过", policy.name)
            return

        task = create_task(
            db=db,
            action=action,
            resources=resources,
            operator=f"schedule:{policy.name}",
            trigger="schedule",
            policy_id=policy.id,
            target_app_id=policy.target_app_id,
            ordered=ordered,
        )
        now = _now()
        # 运行状态回写：动作级（若有）+ 策略级镜像
        targets = [t for t in ([action_obj, policy]) if t is not None]
        for t in targets:
            t.last_run_at = now
            t.last_status = task.status
            t.last_task_id = task.id
        db.commit()
        logger.info("策略 %s 已触发：%s %d 个资源", policy.name, action, len(resources))
    except Exception as exc:  # noqa: BLE001
        logger.exception("定时策略 %s 执行异常：%s", policy_id, exc)
    finally:
        db.close()


def _resolve_policy_resources(db, policy: SchedulePolicy) -> list[Resource]:
    """按策略范围解析出资源清单。"""
    if policy.scope == "app" and policy.target_app_id:
        rows = db.scalars(
            select(Resource).where(
                Resource.effective_app_id == policy.target_app_id,
                Resource.managed.is_(True),
                Resource.deleted_on_cloud.is_(False),
            )
        ).all()
    elif policy.scope == "resource" and policy.target_resource_ids:
        rows = db.scalars(
            select(Resource).where(
                Resource.id.in_(policy.target_resource_ids),
                Resource.managed.is_(True),
                Resource.deleted_on_cloud.is_(False),
            )
        ).all()
    else:
        rows = []
    return list(rows)


def _run_auto_sync() -> None:
    """资源自动同步。"""
    from .sync import sync_all

    db: Session = SessionLocal()
    try:
        results = sync_all(db)
        ok = sum(1 for r in results if r["ok"])
        logger.info("自动同步完成：%d/%d 个账号成功", ok, len(results))
        # 同步后做开机会话对账：实例已全部停机的会话自动归档到「已关闭」
        try:
            n = reconcile_running_sessions(db)
            if n:
                logger.info("自动同步后对账：%d 个开机会话已自动归档", n)
        except Exception as exc:  # noqa: BLE001
            logger.exception("开机会话对账异常：%s", exc)
    except Exception as exc:  # noqa: BLE001
        logger.exception("自动同步异常：%s", exc)
    finally:
        db.close()


def reconcile_running_sessions(db: Session) -> int:
    """每日同步后，将「实例已全部停机」的开机会话自动归档到「已关闭」。

    解决逻辑分歧：从「资源清单」直接关机只更新 Resource.status，不触碰
    OperationTask.closed_at，导致开机会话一直停留在「运行中」。本函数在
    sync_all 之后调用，依据各实例最新云状态做闭环。

    仅处理手动开机会话（trigger='manual'）：定时策略产生的开机任务
    （trigger='schedule'）属周期性调度，自身有执行日志与归档机制，不写
    closed_at，若纳入对账会在次日同步时被误判为「未关闭会话」而归档，
    产生系统自动关机的噪音记录。

    判定规则（已与用户确认）：会话下全部目标实例均已 stopped（或云上已释放
    deleted_on_cloud）才归档；只要任一实例仍在运行，会话保持运行中。
    """
    sessions = db.scalars(
        select(OperationTask).where(
            OperationTask.action == "start",
            OperationTask.trigger == "manual",
            OperationTask.closed_at.is_(None),
        )
    ).all()
    if not sessions:
        return 0

    moved = 0
    now = _now()
    for task in sessions:
        item_ids = [i.resource_id for i in task.items if i.resource_id]
        if not item_ids:
            continue
        resources = db.scalars(
            select(Resource).where(Resource.id.in_(item_ids))
        ).all()
        # 证据不完整（有实例记录缺失）时保守跳过，避免误归档
        if len(resources) != len(item_ids):
            logger.warning("会话 #%s 部分实例记录缺失，跳过自动归档", task.id)
            continue
        # 全部已停机（或云上已释放）才归档
        all_down = all(
            (r.status or "").lower() == "stopped" or bool(r.deleted_on_cloud)
            for r in resources
        )
        if not all_down:
            continue
        _auto_close_session(db, task, resources, now)
        moved += 1

    return moved


def _auto_close_session(db: Session, task: OperationTask, resources: list, now) -> None:
    """为开机会话生成一条「留痕」stop 任务（不下发云端），并归档原会话（闭环）。"""
    from .executor import write_audit  # 延迟导入，避免循环依赖

    # 1) 留痕 stop 任务：status=success，items 标记为 skipped（云上早已停机）
    stop_task = OperationTask(
        action="stop",
        scope=task.scope,
        trigger="auto",
        operator="system(sync-reconcile)",
        status=TaskStatus.SUCCESS.value,
        total=len(resources),
        succeed=len(resources),
        failed=0,
        skipped=0,
        started_at=now,
        finished_at=now,
        created_at=now,
        target_app_id=task.target_app_id,
    )
    db.add(stop_task)
    db.flush()
    for r in resources:
        db.add(TaskItem(
            task_id=stop_task.id,
            resource_id=r.id,
            cloud_resource_id=r.resource_id,
            resource_name=r.resource_name,
            resource_type=r.resource_type,
            account_name=(r.account.name if r.account else ""),
            status=ItemStatus.SKIPPED.value,
            message="云上已处于关机状态，由每日同步自动归档",
            finished_at=now,
        ))

    # 2) 归档原会话（闭环）
    task.closed_at = now
    task.close_task_id = stop_task.id

    # 3) 审计留痕
    names = "、".join(r.resource_name or r.resource_id for r in resources)
    write_audit(
        db, "system(sync-reconcile)", "stop",
        target=f"开机会话#{task.id}（{names}）",
        detail=(f"每日同步检测到实例已全部停机，自动归档开机会话#{task.id}"
                f"（共 {len(resources)} 个实例）"),
        client_ip="",
    )
    db.commit()


# ---------------------------------------------------------------------------
# 调度器生命周期
# ---------------------------------------------------------------------------
def _parse_cron(expr: str, tz: str, start_date=None, end_date=None) -> CronTrigger:
    """解析 5 段 cron（分 时 日 月 周），并施加生效范围约束。

    start_date/end_date 必须传给 CronTrigger 本身；若作为 add_job 的 trigger_args
    传入，由于这里用的是 CronTrigger 实例，APScheduler 会忽略这些参数。
    """
    parts = (expr or "").split()
    if len(parts) != 5:
        raise ValueError(f"cron 表达式必须是 5 段（分 时 日 月 周），当前为：{expr}")
    minute, hour, day, month, day_of_week = parts
    return CronTrigger(
        minute=minute, hour=hour, day=day, month=month,
        day_of_week=day_of_week, timezone=tz or "Asia/Shanghai",
        start_date=start_date, end_date=end_date,
    )


def sync_policy_jobs() -> None:
    """把数据库中的启用策略同步到调度器（新增/更新/删除）。"""
    sched = _scheduler
    if sched is None:
        return

    db: Session = SessionLocal()
    try:
        policies = db.scalars(select(SchedulePolicy)).all()
        # desired: job_id -> (policy, action_obj|None, cron_expr, action_label)
        desired: dict[str, tuple] = {}
        for p in policies:
            if not p.enabled:
                continue
            if p.actions:
                for a in p.actions:
                    if not a.enabled:
                        continue
                    job_id = f"{JOB_PREFIX}{p.id}_a{a.id}"
                    desired[job_id] = (p, a, a.cron_expr,
                                       "开机" if a.action == "start" else "关机")
            else:
                # 存量单动作策略：无子表，回退主表单动作
                job_id = f"{JOB_PREFIX}{p.id}"
                desired[job_id] = (p, None, p.cron_expr,
                                   "开机" if p.action == "start" else "关机")

        existing = {job.id for job in sched.get_jobs() if str(job.id).startswith(JOB_PREFIX)}

        # 删除多余
        for job_id in existing - set(desired):
            sched.remove_job(job_id)

        # 新增 / 更新
        for job_id, (p, action_obj, cron_expr, action_label) in desired.items():
            try:
                trigger = _parse_cron(cron_expr, p.timezone, p.start_date, p.end_date)
            except Exception as exc:  # noqa: BLE001
                logger.error("策略 %s 的 cron 表达式非法（%s）：%s", p.name, cron_expr, exc)
                continue

            args = [p.id] + ([action_obj.id] if action_obj is not None else [])
            sched.add_job(
                _run_policy,
                trigger=trigger,
                id=job_id,
                args=args,
                name=f"[{action_label}] {p.name}",
                replace_existing=True,
                misfire_grace_time=3600,
                coalesce=True,
                max_instances=1,
            )

            # 回写下次执行时间（统一转为 UTC naive 落库）
            job = sched.get_job(job_id)
            next_run = (job.next_run_time.astimezone(timezone.utc).replace(tzinfo=None)
                        if job and job.next_run_time else None)
            if action_obj is not None:
                action_obj.next_run_at = next_run
            else:
                p.next_run_at = next_run
        # 停用的策略及其动作清空 next_run_at
        for p in policies:
            if not p.enabled:
                p.next_run_at = None
                for a in p.actions:
                    a.next_run_at = None
            else:
                for a in p.actions:
                    if not a.enabled:
                        a.next_run_at = None
        db.commit()
    finally:
        db.close()


def start_scheduler() -> BackgroundScheduler | None:
    """启动调度器（幂等）。"""
    global _scheduler
    if _scheduler is not None and _scheduler.running:
        return _scheduler

    jobstores = {"default": SQLAlchemyJobStore(engine=engine, tablename="apscheduler_jobs")}
    _scheduler = BackgroundScheduler(
        jobstores=jobstores,
        timezone="Asia/Shanghai",
        job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 3600},
    )

    try:
        _scheduler.start()
    except Exception as exc:  # noqa: BLE001
        logger.error("调度器启动失败：%s", exc)
        return None

    # 注册资源自动同步（时间点来自「系统设置」页面，回退解析 env.SYNC_CRON）
    try:
        _register_auto_sync_jobs(_scheduler)
    except Exception as exc:  # noqa: BLE001
        logger.error("注册自动同步任务失败：%s", exc)

    # 加载定时策略
    sync_policy_jobs()

    atexit.register(shutdown_scheduler)
    logger.info("调度器已启动（时区 Asia/Shanghai）")
    return _scheduler


def shutdown_scheduler() -> None:
    global _scheduler
    if _scheduler and _scheduler.running:
        _scheduler.shutdown(wait=False)
        logger.info("调度器已停止")
    _scheduler = None


def get_scheduler() -> BackgroundScheduler | None:
    return _scheduler


def trigger_policy_now(policy_id: int, action_id: int | None = None) -> int | None:
    """立即执行一次策略的指定动作，返回新建的 task_id。"""
    from .executor import create_task

    db: Session = SessionLocal()
    try:
        policy = db.get(SchedulePolicy, policy_id)
        if policy is None:
            return None
        action_obj = db.get(SchedulePolicyAction, action_id) if action_id is not None else None
        action = action_obj.action if action_obj is not None else policy.action
        ordered = action_obj.ordered if action_obj is not None else policy.ordered
        resources = _resolve_policy_resources(db, policy)
        if not resources:
            return None
        task = create_task(
            db=db, action=action, resources=resources,
            operator=f"manual:{policy.name}", trigger="schedule",
            policy_id=policy.id, target_app_id=policy.target_app_id,
            ordered=ordered,
        )
        return task.id
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 自动同步配置（页面可配置，DB 持久化，运行时可动态重建）
# ---------------------------------------------------------------------------
def load_sync_config() -> dict:
    """读取自动同步配置：优先 DB system_settings，其次回退解析 env.SYNC_CRON。"""
    try:
        db = SessionLocal()
        try:
            row = db.get(SystemSetting, "sync_cron")
            if row and row.value:
                return json.loads(row.value)
        finally:
            db.close()
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取系统设置失败，回退 env：%s", exc)
    return _parse_env_sync_cron(settings.SYNC_CRON)


def _parse_env_sync_cron(expr: str) -> dict:
    """把 env 的 5 段 cron（可多段 `;` 分隔）解析为 {times, weekdays_only}。"""
    raw = (expr or "").replace("\n", ";")
    parts = [e.strip() for e in raw.split(";") if e.strip()]
    times, dows = [], []
    for p in parts:
        f = p.split()
        if len(f) != 5:
            continue
        minute, hour, _day, _month, dow = f
        try:
            times.append(f"{int(hour):02d}:{int(minute):02d}")
            dows.append(dow)
        except ValueError:
            continue
    return {"times": times or ["09:00"], "weekdays_only": _dows_weekday_only(dows)}


def _dows_weekday_only(dows: list[str]) -> bool:
    if not dows:
        return True
    for d in dows:
        s = d.replace(" ", "")
        if s == "*":
            return False
        if "6" in s or "0" in s or "7" in s:  # 含周六 / 周日
            return False
    return True


def _config_to_crons(times: list[str], weekdays_only: bool) -> list[str]:
    dow = "1-5" if weekdays_only else "*"
    exprs = []
    for t in times:
        try:
            hh, mm = (int(x) for x in t.split(":"))
        except (ValueError, AttributeError):
            continue
        exprs.append(f"{mm} {hh} * * {dow}")
    return exprs


def _register_auto_sync_jobs(sched: BackgroundScheduler) -> None:
    """按当前配置注册 / 重建自动同步 job（先清理旧的 resource_auto_sync_*）。"""
    for _old in [j for j in sched.get_jobs() if str(j.id).startswith(SYNC_JOB_ID)]:
        try:
            sched.remove_job(_old.id)
        except Exception:  # noqa: BLE001
            pass
    cfg = load_sync_config()
    exprs = _config_to_crons(cfg.get("times", []), cfg.get("weekdays_only", True))
    for idx, expr in enumerate(exprs, start=1):
        try:
            trigger = _parse_cron(expr, "Asia/Shanghai")
        except Exception as exc:  # noqa: BLE001
            logger.error("注册自动同步任务失败（cron=%s）：%s", expr, exc)
            continue
        sched.add_job(
            _run_auto_sync, trigger=trigger, id=f"{SYNC_JOB_ID}_{idx}",
            name=f"资源自动同步#{idx}", replace_existing=True,
            misfire_grace_time=3600, coalesce=True, max_instances=1,
        )


def reschedule_auto_sync(times: list[str], weekdays_only: bool) -> bool:
    """运行时动态重建自动同步调度（保存系统设置后调用，无需重启）。"""
    sched = _scheduler
    if sched is None or not sched.running:
        return False
    _register_auto_sync_jobs(sched)
    return True


def preview_next_runs(times: list[str], weekdays_only: bool, limit: int = 6) -> list[str]:
    """计算各时间点的下次执行时间（北京时间），供前端预览。"""
    from apscheduler.triggers.cron import CronTrigger

    dow = "1-5" if weekdays_only else "*"
    tz = timezone(timedelta(hours=8))
    now = datetime.now(tz)
    out: list[str] = []
    for t in times:
        try:
            hh, mm = (int(x) for x in t.split(":"))
        except (ValueError, AttributeError):
            continue
        try:
            trg = CronTrigger(hour=hh, minute=mm, day_of_week=dow, timezone="Asia/Shanghai")
            nxt = trg.get_next_fire_time(None, now)
        except Exception:  # noqa: BLE001
            continue
        if nxt:
            out.append(nxt.astimezone(tz).strftime("%Y-%m-%d %H:%M"))
        if len(out) >= limit:
            break
    return out
